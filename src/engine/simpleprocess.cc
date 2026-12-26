/* -*- C++ -*-
 *  This file is part of ART.
 *
 *  Copyright (c) 2004-2010 Gabor Horvath <hgabor@rawtherapee.com>
 *  Copyright (c) 2017-2026 Alberto Griggio <alberto.griggio@gmail.com>
 *
 *  ART is free software: you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation, either version 3 of the License, or
 *  (at your option) any later version.
 *
 *  ART is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 *
 *  You should have received a copy of the GNU General Public License
 *  along with ART.  If not, see <http://www.gnu.org/licenses/>.
 */
#include <iostream>
#include "../utils/multilangmgr.h"
#include "../gui/options.h"
#include "clutstore.h"
#include "colortemp.h"
#include "curves.h"
#include "iccstore.h"
#include "imagesource.h"
#include "improcfun.h"
#include "ipprintprojection.h"
#include "pipelineprofile.h"
#include "metadata.h"
#include "mytime.h"
#include "processingjob.h"
#include "rawimagesource.h"
#include "rescale.h"
#include "rtengine.h"
#include "threadpool.h"
#include <glibmm.h>

#undef THREAD_PRIORITY_NORMAL

namespace art { namespace engine {
extern const Settings *settings;

namespace {

class ImageProcessor {
public:
    ImageProcessor(ProcessingJob *pjob, int &errorCode, ProgressListener *pl,
                   bool flush)
        : job(static_cast<ProcessingJobImpl *>(pjob)), errorCode(errorCode),
          pl(pl), flush(flush),
          // internal state
          ii(nullptr), imgsrc(nullptr), fw(0), fh(0), scale_factor(1.0), tr(0),
          pp(0, 0, 0, 0, 0), dnstore(), pipeline_scale(1.0), stop(false),
          crop_region(false), export_audit(pjob ? pjob->exportAuditOut() : nullptr)
    {
    }

    // sample-only mode: run the init stage up to the white balance and
    // sample, instead of producing an image
    void setSampling(const SpotRequest *req, SpotResult *res)
    {
        sample_req = req;
        sample_res = res;
    }

    // stage-statistics mode: run the normal pipeline up to the CONVERTED tap
    // (after the film and colour conversions) and compute the statistics,
    // instead of producing an image
    void setStageStats(const StageStatsRequest *req, StageStatsResult *res)
    {
        stats_req = req;
        stats_res = res;
    }

    Imagefloat *operator()()
    {
        if (!job->fast || stats_req ||
            job->renderIntent() == RenderIntent::SCENE_LINEAR) {
            return normal_pipeline();
        } else {
            return fast_pipeline();
        }
    }

private:
    Imagefloat *normal_pipeline()
    {
        if (settings->verbose) {
            std::cout << "Processing with the normal pipeline" << std::endl;
        }

        if (!stage_init(false)) {
            return nullptr;
        }

        if (job->renderIntent() == RenderIntent::SCENE_LINEAR) {
            return stage_scene_linear();
        }

        if (!stage_denoise()) {
            return nullptr;
        }
        stage_transform();
        return stage_finish(false);
    }

    Imagefloat *fast_pipeline()
    {
        if (!job->pparams.resize.enabled) {
            return normal_pipeline();
        }

        if (settings->verbose) {
            std::cout << "Processing with the fast pipeline" << std::endl;
        }

        // pl = nullptr;

        if (!stage_init(true)) {
            return nullptr;
        }

        stage_early_resize();
        if (!stage_denoise()) {
            return nullptr;
        }
        stage_transform();
        return stage_finish(true);
    }

    bool stage_init(bool is_fast)
    {
        errorCode = 0;

        if (pl) {
            pl->setProgressStr("PROGRESSBAR_PROCESSING");
            pl->setProgress(0.0);
        }

        ii = job->initialImage;

        if (!ii) {
            ii = InitialImage::load(job->fname, job->isRaw, &errorCode);

            if (errorCode) {
                if (!sample_req && !stats_req) {
                    // processImage() consumes the job on failure;
                    // sampleSpots() and stageStats() never do
                    delete job;
                }
                return false; // return nullptr;
            }
        }

        resolveEffectiveProcParams(job->pparams, effectiveParams,
                                   &suppressedTools);
        procparams::ProcParams &params = effectiveParams;

        if (export_audit) {
            *export_audit = ExportAuditInfo();
            export_audit->renderIntent =
                (job->renderIntent() == RenderIntent::SCENE_LINEAR)
                    ? "scene_linear"
                    : "display";
            export_audit->requestedDrt =
                params.printProjection.enabled
                    ? PrintProjectionParams::targetToString(
                          params.printProjection.target)
                    : std::string("legacy");
            export_audit->workingProfile = params.icm.workingProfile.raw();
            export_audit->suppressedTools = suppressedTools;
            export_audit->outputProfile = params.icm.outputProfile.raw();
        }

        // acquire image from imagesource
        imgsrc = ii->getImageSource();

        tr = getCoarseBitMask(params.coarse);
        if (imgsrc->getSensorType() == ST_BAYER) {
            if (params.raw.bayersensor.method !=
                RAWParams::BayerSensor::Method::PIXELSHIFT) {
                imgsrc->setBorder(params.raw.bayersensor.border);
            } else {
                imgsrc->setBorder(std::max(params.raw.bayersensor.border, 2));
            }
        } else if (imgsrc->getSensorType() == ST_FUJI_XTRANS) {
            imgsrc->setBorder(params.raw.xtranssensor.border);
        }
        imgsrc->getFullSize(fw, fh, tr);

        if (sample_req &&
            checkSpots(fw, fh, *sample_req, *sample_res) !=
                SpotStatus::OK) {
            return false;
        }

        if (stats_req &&
            (stats_req->stage == SpotStage::PROJECTION_INPUT ||
             stats_req->stage == SpotStage::PROJECTED) &&
            !params.printProjection.enabled) {
            if (stats_res) {
                stats_res->error =
                    "stage_unavailable: printProjection must be enabled for "
                    "projection_input or projected stage-stats";
            }
            if (!job->initialImage) {
                ii->decreaseRef();
            }
            return false;
        }

        if (job->renderIntent() == RenderIntent::SCENE_LINEAR &&
            params.icm.outputProfile !=
                ColorManagementParams::NoProfileString) {
            const std::string msg =
                "unsupported_intent: scene_linear export requires output "
                "profile (none)";
            std::cerr << msg << "\n";
            if (export_audit) {
                export_audit->errorCode = "unsupported_intent";
                export_audit->errorMessage = msg;
            }
            errorCode = 1;
            if (!job->initialImage) {
                ii->decreaseRef();
            }
            delete job;
            job = nullptr;
            return false;
        }

        // check the crop params
        if (!params.crop.hasGeometry()) {
            params.crop.setDefaultGeometry(fw, fh);
        }

        if (params.crop.x > fw || params.crop.y > fh) {
            // the crop is completely out of the image, so we disable the crop
            params.crop.enabled = false;
            // and we set the values to the defaults
            params.crop.x = 0;
            params.crop.y = 0;
            params.crop.w = fw;
            params.crop.h = fh;
        } else {
            if (params.crop.x < 0) {
                params.crop.x = 0;
            }

            if (params.crop.y < 0) {
                params.crop.y = 0;
            }

            if (params.crop.w <= 0 ||
                (params.crop.x + params.crop.w) > fw) {
                // crop overflow in the width dimension ; we trim it
                params.crop.w = fw - params.crop.x;
            }

            if (params.crop.h <= 0 ||
                (params.crop.y + params.crop.h) > fh) {
                // crop overflow in the height dimension ; we trim it
                params.crop.h = fh - params.crop.y;
            }
        }

        ipf_p.reset(new ImProcFunctions(&params, true));
        ImProcFunctions &ipf = *(ipf_p.get());
        ipf.setPipeline(ImProcFunctions::Pipeline::OUTPUT);
        ipf.resetPrintProjectionState();
        ipf.setPrintProjectionAccessPolicy(job->printStockAccessPolicy());
        scale_factor = 1.0;
        if (is_fast) {
            int imw, imh;
            scale_factor = ipf.resizeScale(&params, fw, fh, imw, imh);
            adjust_procparams(scale_factor);
        }

        imgsrc->setCurrentFrame(params.raw.bayersensor.imageNum);

        // set the color temperature
        currWB = ColorTemp();
        if (params.wb.enabled) {
            switch (params.wb.method) {
            case WBParams::CAMERA:
                currWB = imgsrc->getWB();
                break;
            case WBParams::CUSTOM_TEMP:
                currWB = ColorTemp(params.wb.temperature, params.wb.green,
                                   params.wb.equal, "Custom");
                break;
            case WBParams::CUSTOM_MULT_LEGACY:
                currWB = ColorTemp(params.wb.mult[0], params.wb.mult[1],
                                   params.wb.mult[2], 1.0);
                break;
            case WBParams::CUSTOM_MULT: {
                double rm = params.wb.mult[0];
                double gm = params.wb.mult[1];
                double bm = params.wb.mult[2];
                imgsrc->wbCamera2Mul(rm, gm, bm);
                currWB = ColorTemp(rm, gm, bm); //, 1.0);
            } break;
            case WBParams::AUTO:
            default:
                currWB = ColorTemp();
            }
        }

        {
            ART_PROFILE_SCOPE("raw:preprocess");
        imgsrc->preprocess(params.raw, params.lensProf, params.coarse,
                           params.denoise.enabled, currWB);
        }

        if (pl) {
            pl->setProgress(0.20);
        }
        bool autoContrast =
            imgsrc->getSensorType() == ST_BAYER
                ? params.raw.bayersensor.dualDemosaicAutoContrast
                : params.raw.xtranssensor.dualDemosaicAutoContrast;
        double contrastThreshold =
            imgsrc->getSensorType() == ST_BAYER
                ? params.raw.bayersensor.dualDemosaicContrast
                : params.raw.xtranssensor.dualDemosaicContrast;
        {
            ART_PROFILE_SCOPE("raw:demosaic");
            imgsrc->demosaic(params.raw, autoContrast, contrastThreshold);
        }

        if (params.wb.method == WBParams::AUTO) {
            double rm, gm, bm;
            imgsrc->getAutoWBMultipliers(rm, gm, bm);
            if (rm != -1.) {
                if (params.wb.equal == 1) {
                    currWB = ColorTemp(rm, gm, bm);
                } else {
                    currWB = ColorTemp(rm, gm, bm, params.wb.equal);
                }
            } else {
                currWB.useDefaults(params.wb.equal);
            }
        }

        if (sample_req) {
            sampleSpots(ipf, imgsrc, currWB, params, fw, fh, *sample_req,
                        *sample_res);
            return false;
        }

        if (pl) {
            pl->setProgress(0.30);
        }
        pp = PreviewProps(0, 0, fw, fh, 1);
        crop_region = setup_crop_region(is_fast);

        if (pl) {
            pl->setProgress(0.40);
        }

        // imgsrc->HLRecovery_Global(params.exposure);

        if (pl) {
            pl->setProgress(0.45);
        }

        if (params.denoise.enabled) {
            {
                ART_PROFILE_SCOPE("denoise:params");
                ipf.denoiseComputeParams(imgsrc, currWB, dnstore, params.denoise);
            }
        }

        if (crop_region) {
            int w, h;
            imgsrc->getSize(pp, w, h);
            img = new Imagefloat(w, h);
        } else {
            img = new Imagefloat(fw, fh);
        }
        const bool rawFilmInput =
            imgsrc->isRAW() && params.filmNegative.enabled &&
            params.filmNegative.colorSpace ==
                FilmNegativeParams::ColorSpace::INPUT;
        const ColorTemp getImageWB = rawFilmInput ? ColorTemp() : currWB;
        {
            ART_PROFILE_SCOPE("raw:getImage");
            imgsrc->getImage(getImageWB, tr, img, pp, params.exposure,
                             params.raw);
        }
        img->assignColorSpace(params.icm.workingProfile);

        if (pl) {
            pl->setProgress(0.50);
        }

        if (params.toneCurve.histmatching) {
            if (!params.toneCurve.fromHistMatching) {
                imgsrc->getAutoMatchedToneCurve(params.icm,
                                                params.toneCurve.curve,
                                                params.toneCurve.curve2);
            }
        }
        if (params.logenc.enabled && params.logenc.autocompute) {
            ipf.getAutoLog(imgsrc, params.logenc);
        }
        if (params.sharpening.enabled && params.sharpening.deconvAutoRadius) {
            float r = 0.f;
            if (imgsrc->getDeconvAutoRadius(&r)) {
                params.sharpening.deconvradius = r;
            }
        }

        // Spot Removal
        if (params.spot.enabled && !params.spot.entries.empty()) {
            ipf.removeSpots(img, imgsrc, params.spot.entries, pp, currWB,
                            nullptr, tr, nullptr);
        }

        if (flush) {
            imgsrc->flushRawData();
            imgsrc->flushRGB();
        }

        return true;
    }

    // last line of defence against NaN/Inf: report which stage let them in
    void sanitize(const char *where)
    {
        const size_t bad = img->sanitize();
        if (bad && settings->verbose) {
            printf("WARNING: replaced %zu NaN samples after %s\n", bad,
                   where);
        }
    }

    // Failure after stage_init: release everything we own, including the
    // job (processImage() always consumes it). Always returns false.
    bool fail()
    {
        errorCode = 1;
        stop = true;
        ipf_p.reset(); // it points into job->pparams
        delete img;
        img = nullptr;
        if (!job->initialImage) {
            ii->decreaseRef();
        }
        if (!sample_req && !stats_req) {
            delete job;
        }
        job = nullptr;
        return false;
    }

    // Shared converted-stage operation (P2 #18): input colour conversion +
    // optional Film Negative inversion + NaN sanitization, shared by
    // stage_denoise() and stage_scene_linear() so the two never diverge.
    bool run_converted_stage(std::vector<uint8_t> *floorHitMaskOut = nullptr)
    {
        procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        if (!params.filmNegative.enabled) {
            ART_PROFILE_SCOPE("input-profile");
            imgsrc->convertColorSpace(img, params.icm, currWB);
        } else if (params.filmNegative.colorSpace ==
                   FilmNegativeParams::ColorSpace::WORKING) {
            {
                ART_PROFILE_SCOPE("input-profile");
                imgsrc->convertColorSpace(img, params.icm, currWB);
            }
            ipf.filmNegativeProcess(img, img, params.filmNegative, params.raw,
                                    imgsrc, currWB, floorHitMaskOut);
            if (ipf.filmNegativeContractFailed()) {
                const std::string msg =
                    "the film negative conversion failed (see the message above)";
                if (stats_res) {
                    stats_res->error = msg;
                }
                if (export_audit) {
                    export_audit->errorCode = "film_negative_failed";
                    export_audit->errorMessage = msg;
                }
                return fail();
            }
        } else { // INPUT: linearize TRC only (non-RAW) or linear sensor RGB (RAW);
                 // never push the inverted positive back through the input ICC TRC!
            if (!imgsrc->isRAW()) {
                ART_PROFILE_SCOPE("input-trc");
                imgsrc->linearizeInputTRC(img, params.icm);
            }
            ipf.filmNegativeProcess(img, img, params.filmNegative, params.raw,
                                    imgsrc, currWB, floorHitMaskOut);
            if (ipf.filmNegativeContractFailed()) {
                const std::string msg =
                    "the film negative conversion failed (see the message above)";
                if (stats_res) {
                    stats_res->error = msg;
                }
                if (export_audit) {
                    export_audit->errorCode = "film_negative_failed";
                    export_audit->errorMessage = msg;
                }
                return fail();
            }
        }
        sanitize("input");
        return true;
    }

    bool stage_denoise()
    {
        procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        if (params.filmNegative.enabled && params.vignetting.enabled &&
            params.vignetting.amount != 0) {
            // Not a failure (the listener's error() fails a batch entry).
            std::cerr << art::utils::M("TP_FILMNEGATIVE_WARN_MANUAL_VIGNETTING")
                      << std::endl;
        }

        std::vector<uint8_t> floorHitMask;
        if (!run_converted_stage(stats_req ? &floorHitMask : nullptr)) {
            return false;
        }

        if (stats_req && stats_req->stage == SpotStage::CONVERTED) {
            // the CONVERTED tap: nothing of the pipeline after this runs
            filmStageStats(img, params, *stats_req, *stats_res,
                           floorHitMask.empty() ? nullptr : &floorHitMask);
            ipf_p.reset(); // it points into effectiveParams
            delete img;
            img = nullptr;
            if (!job->initialImage) {
                ii->decreaseRef();
            }
            return false; // the caller still owns the job
        }
        if (params.denoise.enabled) {
            ART_PROFILE_SCOPE("denoise");
            ipf.denoise(imgsrc, currWB, img, params.denoise);
        }
        return true;
    }

    // Explicit scene_linear export intent (Section 1.3):
    // full-resolution converted linear working RGB before denoise/DRT/display trims,
    // with optional crop in that coordinate system, signed and unbounded.
    Imagefloat *stage_scene_linear()
    {
        procparams::ProcParams &params = effectiveParams;

        if (!run_converted_stage(nullptr)) {
            return nullptr;
        }
        img->setMode(Imagefloat::Mode::RGB, true);

        if (params.crop.enabled && !crop_region) {
            const int iw = img->getWidth();
            const int ih = img->getHeight();
            const int cx = std::max(0, std::min(params.crop.x, iw - 1));
            const int cy = std::max(0, std::min(params.crop.y, ih - 1));
            const int cw = std::max(1, std::min(params.crop.w, iw - cx));
            const int ch = std::max(1, std::min(params.crop.h, ih - cy));
            Imagefloat *cropped = new Imagefloat(cw, ch, img);
#ifdef _OPENMP
#pragma omp parallel for
#endif
            for (int row = 0; row < ch; ++row) {
                for (int col = 0; col < cw; ++col) {
                    cropped->r(row, col) = img->r(row + cy, col + cx);
                    cropped->g(row, col) = img->g(row + cy, col + cx);
                    cropped->b(row, col) = img->b(row + cy, col + cx);
                }
            }
            delete img;
            img = cropped;
        }

        Imagefloat *readyImg = img;
        img = nullptr;

        // Attach linear working ICC profile without converting pixels
        cmsHPROFILE wp =
            ICCStore::getInstance()->workingSpace(params.icm.workingProfile);
        if (wp) {
            ProfileContent wpc(wp);
            readyImg->setOutputProfile(wpc.getData().c_str(),
                                       wpc.getData().size());
        } else {
            readyImg->setOutputProfile(nullptr, 0);
        }

        if (export_audit) {
            export_audit->effectiveDrt = "none";
            export_audit->gamutCompressorActive = false;
            export_audit->gamutCompressed = false;
            export_audit->gamutAffectedFrac = 0.0;
            export_audit->gamutPath = "scene_linear";
        }

        ipf_p.reset();
        if (!job->initialImage) {
            ii->decreaseRef();
        }
        delete job;
        job = nullptr;
        return readyImg;
    }

    void stage_transform()
    {
        procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        sanitize("denoise");

        stop = ipf.process(ImProcFunctions::Stage::STAGE_0, img);

        // perform transform (excepted resizing)
        if (ipf.needsTransform()) {
            if (params.distortion.enabled && params.distortion.autocompute) {
                params.distortion.amount =
                    ImProcFunctions::getAutoDistor(imgsrc->getFileName(), 400);
            }

            Imagefloat *trImg = nullptr;
            if (crop_region) {
                // straight into the crop
                trImg = new Imagefloat(params.crop.w, params.crop.h, img);
            } else if (ipf.needsLuminanceOnly()) {
                trImg = img;
            } else {
                trImg = new Imagefloat(fw, fh, img);
            }
            {
                ART_PROFILE_SCOPE("transform");
            ipf.transform(img, trImg, crop_region ? params.crop.x : 0,
                          crop_region ? params.crop.y : 0, pp.getX(),
                          pp.getY(), fw, fh, fw, fh, imgsrc->getMetaData(),
                          imgsrc->getRotateDegree(), true);
            }
            if (trImg != img) {
                delete img;
                img = trImg;
            }
        }
    }

    Imagefloat *stage_finish(bool is_fast)
    {
        procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        int cx = 0, cy = 0, cw = img->getWidth(), ch = img->getHeight();
        if (crop_region) {
            // img is the crop already
            cx = params.crop.x;
            cy = params.crop.y;
            ipf.setViewport(cx, cy, fw, fh);
        } else if (params.crop.enabled) {
            int iw = img->getWidth();
            int ih = img->getHeight();

            cx = params.crop.x * scale_factor + 0.5;
            cy = params.crop.y * scale_factor + 0.5;
            cw = std::min(int(params.crop.w * scale_factor + 0.5), iw - cx);
            ch = std::min(int(params.crop.h * scale_factor + 0.5), ih - cy);

            ipf.setViewport(cx, cy, iw, ih);

            Imagefloat *tmpimg = new Imagefloat(cw, ch, img);
#ifdef _OPENMP
#pragma omp parallel for
#endif
            for (int row = 0; row < ch; row++) {
                for (int col = 0; col < cw; col++) {
                    tmpimg->r(row, col) = img->r(row + cy, col + cx);
                    tmpimg->g(row, col) = img->g(row + cy, col + cx);
                    tmpimg->b(row, col) = img->b(row + cy, col + cx);
                }
            }

            delete img;
            img = tmpimg;
        }

        DCPProfile::ApplyState as;
        DCPProfile *dcpProf = imgsrc->getDCP(params.icm, as);

        ipf.setDCPProfile(dcpProf, as);
        stop = stop || ipf.process(ImProcFunctions::Stage::STAGE_1, img);

        if (pl) {
            pl->setProgress(0.55);
        }

        stop = stop || ipf.process(ImProcFunctions::Stage::STAGE_2, img);

        if (stats_req &&
            (stats_req->stage == SpotStage::PROJECTION_INPUT ||
             stats_req->stage == SpotStage::PROJECTED)) {
            if (stop) {
                if (stats_res) {
                    stats_res->error =
                        "stage_unavailable: pipeline stopped for mask "
                        "visualization before printProjection";
                }
                fail();
                return nullptr;
            }
            const int s3Begin =
                ImProcFunctions::stageBegin(ImProcFunctions::Stage::STAGE_3);
            const int projIdx = ImProcFunctions::stepIndex("printProjection");
            if (projIdx < 0) {
                if (stats_res) {
                    stats_res->error =
                        "stage_unavailable: printProjection step not found";
                }
                fail();
                return nullptr;
            }
            ImProcFunctions::StopState st;
            st.stage = int(ImProcFunctions::Stage::STAGE_2);
            if (ipf.processSteps(s3Begin, projIdx, img, st) || st.any()) {
                if (stats_res) {
                    stats_res->error =
                        "stage_unavailable: pipeline stopped for mask "
                        "visualization before printProjection";
                }
                fail();
                return nullptr;
            }
            PrintProjectionMetrics pmetrics;
            const PrintStockAccessPolicy *accessPolicy =
                job->printStockAccessPolicy();
            if (stats_req->stage == SpotStage::PROJECTION_INPUT) {
                PrintProjectionError resolveErr;
                if (!resolvePrintProjectionInfo(params.printProjection,
                                                pmetrics, resolveErr,
                                                accessPolicy)) {
                    if (stats_res) {
                        stats_res->error = resolveErr.full();
                    }
                    fail();
                    return nullptr;
                }
            } else {
                // P1 #7: Compute the exact half-open region [rx0, rx1) x
                // [ry0, ry1) before printProjection so full-resolution rail /
                // density / negative-virtual counters are accumulated strictly
                // inside the requested region.
                PrintProjectionRegion metricsReg;
                const int iw = img->getWidth();
                const int ih = img->getHeight();
                if (stats_req->hasRegion && iw > 0 && ih > 0 &&
                    std::isfinite(stats_req->x0) &&
                    std::isfinite(stats_req->y0) &&
                    std::isfinite(stats_req->x1) &&
                    std::isfinite(stats_req->y1) && stats_req->x0 >= 0 &&
                    stats_req->y0 >= 0 && stats_req->x1 <= 1 &&
                    stats_req->y1 <= 1 && stats_req->x0 < stats_req->x1 &&
                    stats_req->y0 < stats_req->y1) {
                    metricsReg.x0 = std::max(
                        0, std::min(iw - 1, static_cast<int>(std::floor(
                                                stats_req->x0 * iw))));
                    metricsReg.y0 = std::max(
                        0, std::min(ih - 1, static_cast<int>(std::floor(
                                                stats_req->y0 * ih))));
                    metricsReg.x1 = std::max(
                        metricsReg.x0 + 1,
                        std::min(iw, static_cast<int>(
                                         std::ceil(stats_req->x1 * iw))));
                    metricsReg.y1 = std::max(
                        metricsReg.y0 + 1,
                        std::min(ih, static_cast<int>(
                                         std::ceil(stats_req->y1 * ih))));
                } else if (iw > 0 && ih > 0) {
                    metricsReg.x0 = 0;
                    metricsReg.y0 = 0;
                    metricsReg.x1 = iw;
                    metricsReg.y1 = ih;
                }
                ipf.setPrintProjectionMetricsOut(&pmetrics);
                ipf.setPrintProjectionRegion(metricsReg);
                ipf.processSteps(projIdx, projIdx + 1, img, st);
                ipf.setPrintProjectionMetricsOut(nullptr);
                ipf.clearPrintProjectionRegion();
                if (ipf.printProjectionFailed()) {
                    if (stats_res) {
                        stats_res->error = ipf.printProjectionError();
                    }
                    fail();
                    return nullptr;
                }
            }
            projectionStageStats(img, params, *stats_req, *stats_res,
                                 &pmetrics, suppressedTools);
            ipf_p.reset();
            delete img;
            img = nullptr;
            if (!job->initialImage) {
                ii->decreaseRef();
            }
            return nullptr; // caller still owns job
        }

        PrintProjectionMetrics exportMetrics;
        if (export_audit && params.printProjection.enabled) {
            ipf.setPrintProjectionMetricsOut(&exportMetrics);
        }
        stop = stop || ipf.process(ImProcFunctions::Stage::STAGE_3, img);
        ipf.setPrintProjectionMetricsOut(nullptr);
        if (ipf.printProjectionFailed()) {
            if (export_audit) {
                export_audit->errorCode =
                    ipf.printProjectionErrorCode().empty()
                        ? std::string("invalid_projection")
                        : ipf.printProjectionErrorCode();
                export_audit->errorMessage = ipf.printProjectionError();
            }
            fail();
            return nullptr;
        }

        if (pl) {
            pl->setProgress(0.60);
        }

        if (params.resize.enabled) {
            if (!is_fast) {
                int imw, imh;
                double scale = ipf.resizeScale(&params, fw, fh, imw, imh);
                bool allow_upscaling =
                    params.resize.allowUpscaling || params.resize.dataspec == 0;
                if (scale < 1.0 || (scale > 1.0 && allow_upscaling)) {
                    Imagefloat *resized = new Imagefloat(imw, imh, img);
                    { ART_PROFILE_SCOPE("resize");
                      ipf.Lanczos(img, resized, scale); }
                    delete img;
                    img = resized;
                }
            }
        }
        if (params.prsharpening.enabled) {
            ipf.setScale(1);
            ipf.prsharpening(img);
        }

        sanitize("pipeline");

        ART_PROFILE_SCOPE("rgb2out");
        Imagefloat *readyImg = ipf.rgb2out(img, params.icm);
        if (!readyImg || ipf.printProjectionFailed()) {
            if (export_audit && ipf.printProjectionFailed()) {
                export_audit->errorCode =
                    ipf.printProjectionErrorCode().empty()
                        ? std::string("invalid_projection")
                        : ipf.printProjectionErrorCode();
                export_audit->errorMessage = ipf.printProjectionError();
            }
            delete readyImg;
            fail();
            return nullptr;
        }

        if (export_audit) {
            if (ipf.printProjectionApplied()) {
                export_audit->effectiveDrt = exportMetrics.effectiveDrt;
                export_audit->actualView = exportMetrics.actualView;
                export_audit->stockSha256 = exportMetrics.stockSha256;
                export_audit->standardsSha256 = exportMetrics.standardsSha256;
                export_audit->modelType = exportMetrics.modelType;
                export_audit->quality = exportMetrics.quality;
                export_audit->gamutCompressorActive =
                    ipf.printProjectionGamutCompressorActive();
                export_audit->gamutCompressed =
                    ipf.printProjectionGamutCompressed();
                export_audit->gamutAffectedFrac =
                    ipf.printProjectionGamutAffectedFrac();
                export_audit->gamutPath = ipf.printProjectionGamutPath();
            } else {
                export_audit->effectiveDrt =
                    stop ? "diagnostic_stopped" : "legacy";
                export_audit->actualView.clear();
                export_audit->stockSha256.clear();
                export_audit->standardsSha256.clear();
                export_audit->modelType.clear();
                export_audit->quality.clear();
                export_audit->gamutCompressorActive = false;
                export_audit->gamutCompressed = false;
                export_audit->gamutAffectedFrac = 0.0;
                export_audit->gamutPath =
                    stop ? "diagnostic_stopped" : "legacy";
            }
        }

        if (settings->verbose) {
            printf("Output profile_: \"%s\"\n",
                   params.icm.outputProfile.c_str());
        }

        delete img;
        img = nullptr;

        if (pl) {
            pl->setProgress(0.70);
        }

        Exiv2Metadata info(imgsrc->getFileName());
        switch (params.metadata.mode) {
        case MetaDataParams::TUNNEL:
            readyImg->setMetadata(info);
            break;
        case MetaDataParams::EDIT: {
            auto exifpairs = params.metadata.exif;
            if (params.resize.enabled && params.resize.copyPPIToExif) {
                const Glib::ustring val = Glib::ustring::format(params.resize.ppi) + "/1";
                exifpairs["Exif.Image.XResolution"] = val;
                exifpairs["Exif.Image.YResolution"] = val;
                exifpairs["Exif.Image.ResolutionUnit"] = "2";
            }
            info.setExif(exifpairs);
            info.setIptc(params.metadata.iptc);
            if (!(params.metadata.exifKeys.size() == 1 &&
                  params.metadata.exifKeys[0] == "*")) {
                info.setExifKeys(&(params.metadata.exifKeys));
            }
            info.setOutputRating(params,
                                 art::gui::options.thumbnail_rating_mode !=
                                     art::gui::Options::ThumbnailRatingMode::PROCPARAMS);
            readyImg->setMetadata(info);
        }   break;
        default: // case MetaDataParams::STRIP
            // nothing to do
            break;
        }

        // Setting the output curve to readyImg
        if (params.icm.outputProfile != "" &&
            params.icm.outputProfile != ColorManagementParams::NoICMString &&
            params.icm.outputProfile !=
                ColorManagementParams::NoProfileString) {

            cmsHPROFILE jprof = ICCStore::getInstance()->getProfile(
                params.icm.outputProfile); // get outProfile

            if (jprof == nullptr) {
                if (settings->verbose) {
                    printf("\"%s\" ICC output profile not found!\n - use LCMS2 "
                           "substitution\n",
                           params.icm.outputProfile.c_str());
                }
            } else {
                if (settings->verbose) {
                    printf("Using \"%s\" output profile\n",
                           params.icm.outputProfile.c_str());
                }

                ProfileContent pc = ICCStore::getInstance()->getContent(
                    params.icm.outputProfile);
                readyImg->setOutputProfile(pc.getData().c_str(),
                                           pc.getData().size());
            }
        } else if (params.icm.outputProfile ==
                   ColorManagementParams::NoProfileString) {
            if (ipf.printProjectionApplied()) {
                // Design §1.3 / P2 #14: with (none) output profile and active
                // print projection, leave display export untagged.
                readyImg->setOutputProfile(nullptr, 0);
            } else {
                cmsHPROFILE wp = ICCStore::getInstance()->workingSpace(
                    params.icm.workingProfile);
                ProfileContent wpc(wp);
                readyImg->setOutputProfile(wpc.getData().c_str(),
                                           wpc.getData().size());
            }
        } else {
            // No ICM
            readyImg->setOutputProfile(nullptr, 0);
        }

        if (!job->initialImage) {
            ii->decreaseRef();
        }

        delete job;

        if (pl) {
            pl->setProgress(0.75);
        }

        return readyImg;
    }

    void stage_early_resize()
    {
        procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        if (scale_factor == 1.f) {
            return;
        }

        int imw = fw * scale_factor + 0.5;
        int imh = fh * scale_factor + 0.5;

        // if (params.crop.enabled) {
        //     int cx = params.crop.x;
        //     int cy = params.crop.y;
        //     int cw = params.crop.w;
        //     int ch = params.crop.h;

        //     params.crop.x = cx * scale_factor + 0.5;
        //     params.crop.y = cy * scale_factor + 0.5;
        //     params.crop.w = cw * scale_factor + 0.5;
        //     params.crop.h = ch * scale_factor + 0.5;
        // }

        assert(params.resize.enabled);

        // resize image
        bool allow_upscaling =
            params.resize.allowUpscaling || params.resize.dataspec == 0;
        if (allow_upscaling || (imw <= fw && imh <= fh)) {
            Imagefloat *resized = new Imagefloat(imw, imh, img);
            { ART_PROFILE_SCOPE("resize:early");
              ipf.Lanczos(img, resized, scale_factor); }
            delete img;
            img = resized;
        }

        // params.resize.enabled = false;

        fw = imw;
        fh = imh;
    }

    // With a crop, process only the source region it needs, as
    // Crop::setCropSizes() does. Sets pp to that region. Returns false when
    // the full frame is needed.
    bool setup_crop_region(bool is_fast)
    {
        const procparams::ProcParams &params = effectiveParams;
        ImProcFunctions &ipf = *(ipf_p.get());

        if (!params.crop.enabled || is_fast || ipf.stage0NeedsFullImage() ||
            stats_req || job->renderIntent() == RenderIntent::SCENE_LINEAR) {
            return false;
        }
        // Not crop-local: denoise would change near the edges of the region,
        // and film negative takes its reference medians over the image (older
        // profiles). removeSpots() can work on a region, as in the editor, but
        // that is not tested here yet.
        if (params.denoise.enabled || params.filmNegative.enabled ||
            (params.spot.enabled && !params.spot.entries.empty())) {
            return false;
        }
        // transformLuminanceOnly() and transformLCPCAOnly() expect source and
        // destination to have the same origin; perspective would need the
        // whole frame anyway (the editor widens by 100%)
        if (params.vignetting.enabled || params.perspective.enabled ||
            (params.lensProf.needed() && params.lensProf.useCA)) {
            return false;
        }
        // auto distortion is computed later, in stage_transform()
        if (params.distortion.enabled && params.distortion.autocompute) {
            return false;
        }

        int x1 = params.crop.x;
        int y1 = params.crop.y;
        int x2 = x1 + params.crop.w;
        int y2 = y1 + params.crop.h;

        if (ipf.needsTransform()) {
            constexpr int border = 32; // as Crop::borderRequested
            const int bx1 = std::max(x1 - border, 0);
            const int by1 = std::max(y1 - border, 0);
            const int bx2 = std::min(x2 + border, fw);
            const int by2 = std::min(y2 + border, fh);
            int sx, sy, sw, sh;
            ipf.transCoord(fw, fh, bx1, by1, bx2 - bx1, by2 - by1, sx, sy, sw,
                           sh);
            x1 = sx;
            y1 = sy;
            x2 = sx + sw;
            y2 = sy + sh;
            if (params.lensProf.useDist && params.lensProf.needed()) {
                // as check_need_larger_crop_for_transform() in dcrop.cc
                const int dw = int(fw * 0.15 / 2);
                const int dh = int(fh * 0.15 / 2);
                x1 -= dw;
                y1 -= dh;
                x2 += dw;
                y2 += dh;
            }
            x1 = std::max(x1, 0);
            y1 = std::max(y1, 0);
            x2 = std::min(x2, fw);
            y2 = std::min(y2, fh);
        }

        if (double(x2 - x1) * (y2 - y1) >= double(fw) * fh) {
            return false; // nothing to gain
        }

        pp = PreviewProps(x1, y1, x2 - x1, y2 - y1, 1);
        if (settings->verbose) {
            printf("Processing only the region %d,%d %dx%d of %dx%d needed "
                   "for the crop\n",
                   x1, y1, x2 - x1, y2 - y1, fw, fh);
        }
        return true;
    }

    void adjust_procparams(double scale_factor)
    {
        procparams::ProcParams &params = effectiveParams;
        procparams::ProcParams defaultparams;

        ImProcFunctions &ipf = *(ipf_p.get());
        pipeline_scale = 1.0 / scale_factor;
        ipf.setScale(pipeline_scale);

        if (params.raw.xtranssensor.method ==
            procparams::RAWParams::XTransSensor::Method::THREE_PASS) {
            params.raw.xtranssensor.method =
                procparams::RAWParams::XTransSensor::Method::ONE_PASS;
        }

        if (params.raw.bayersensor.method ==
            procparams::RAWParams::BayerSensor::Method::PIXELSHIFT) {
            params.raw.bayersensor.method =
                procparams::RAWParams::BayerSensor::Method::AMAZE;
        }
    }

private:
    ProcessingJobImpl *job;
    int &errorCode;
    ProgressListener *pl;
    bool flush;

    // internal state
    procparams::ProcParams effectiveParams;
    std::vector<std::string> suppressedTools;
    std::unique_ptr<ImProcFunctions> ipf_p;
    InitialImage *ii;
    ImageSource *imgsrc;
    int fw;
    int fh;
    double scale_factor;

    int tr;
    PreviewProps pp;

    ImProcFunctions::DenoiseInfoStore dnstore;

    ColorTemp currWB;
    Imagefloat *img;

    double pipeline_scale;
    bool stop;
    bool crop_region; // pp is the source region of the crop

    const SpotRequest *sample_req = nullptr;
    SpotResult *sample_res = nullptr;
    const StageStatsRequest *stats_req = nullptr;
    StageStatsResult *stats_res = nullptr;
    ExportAuditInfo *export_audit = nullptr;
};

} // namespace

IImagefloat *processImage(ProcessingJob *pjob, int &errorCode,
                          ProgressListener *pl, bool flush)
{
    PipelineTimeReport report("export");
    ImageProcessor proc(pjob, errorCode, pl, flush);
    IImagefloat *res = proc();
    if (pl) {
        pl->pipelineTimes(report.times());
    }
    /* One table per processed image, so a batch run gives a profile per file
     * rather than a single blended one.  No-op unless ART_PROFILE is set. */
    PipelineProfile::report("OUTPUT pipeline");
    return res;
}

bool sampleSpots(ProcessingJob *pjob, const SpotRequest &req, SpotResult &res,
                 int &errorCode)
{
    res = SpotResult();
    ImageProcessor proc(pjob, errorCode, nullptr, false);
    proc.setSampling(&req, &res);
    proc();
    return errorCode == 0 && res.error.empty() &&
           res.spots.size() == req.pos.size();
}

bool stageStats(ProcessingJob *pjob, const StageStatsRequest &req,
                StageStatsResult &res, int &errorCode)
{
    res = StageStatsResult();
    ImageProcessor proc(pjob, errorCode, nullptr, false);
    proc.setStageStats(&req, &res);
    proc();
    return errorCode == 0 && res.error.empty() && res.width > 0;
}

void batchProcessingThread(ProcessingJob *job, BatchProcessingListener *bpl)
{

    ProcessingJob *currentJob = job;

    while (currentJob) {
        auto p = bpl->getBatchProfile();
        if (p &&
            static_cast<ProcessingJobImpl *>(currentJob)->use_batch_profile) {
            p->applyTo(static_cast<ProcessingJobImpl *>(currentJob)->pparams);
        }

        int errorCode;
        IImagefloat *img = processImage(currentJob, errorCode, bpl, true);

        if (errorCode) {
            bpl->error(art::utils::M("MAIN_MSG_CANNOTLOAD"));
            currentJob = nullptr;
        } else {
            try {
                currentJob = bpl->imageReady(img);
            } catch (Glib::Exception &ex) {
                bpl->error(ex.what());
                currentJob = nullptr;
            }
        }
    }
}

void startBatchProcessing(ProcessingJob *job, BatchProcessingListener *bpl)
{
    if (bpl) {
        ThreadPool::add_task(
            ThreadPool::Priority::NORMAL,
            sigc::bind(sigc::ptr_fun(batchProcessingThread), job, bpl));
    }
}

}} // namespace art::engine
