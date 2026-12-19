/* -*- C++ -*-
 *
 *  This file is part of ART.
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

#include "exporter.h"
#include "iimage.h"
#include "imgiomanager.h"
#include "processingjob.h"

namespace art { namespace engine {

void normalizeExportOptions(ExportOptions &opts)
{
    if (opts.format.empty()) {
        opts.format =
            (opts.intent == RenderIntent::SCENE_LINEAR) ? "tif" : "jpg";
    }
    if (opts.bits == -1) {
        if (opts.intent == RenderIntent::SCENE_LINEAR &&
            opts.format == "tif") {
            opts.bits = 32;
            opts.isFloat = true;
        } else if (opts.format == "jpg" || opts.format == "png") {
            opts.bits = 8;
        } else if (opts.format == "tif") {
            opts.bits = 16;
        } else {
            opts.bits = 32;
        }
    }
    if (opts.format == "tif" && opts.bits == 32) {
        opts.isFloat = true;
    }
}


bool validateExportOptions(const ExportOptions &opts,
                           const art::engine::procparams::ProcParams &params,
                           std::string &errOut)
{
    errOut.clear();
    if (opts.intent == RenderIntent::SCENE_LINEAR) {
        if (opts.format != "tif" || !opts.isFloat || opts.bits != 32) {
            errOut = "unsupported_intent: scene_linear export requires "
                     "32-bit float TIFF (--format tif --bits 32 --float)";
            return false;
        }
        if (opts.fast) {
            errOut = "unsupported_intent: scene_linear export cannot be "
                     "combined with --fast";
            return false;
        }
        if (params.icm.outputProfile !=
            art::engine::procparams::ColorManagementParams::NoProfileString) {
            errOut = "unsupported_intent: scene_linear export requires "
                     "output profile (none)";
            return false;
        }
    }
    return true;
}


void applyExportProfile(art::engine::procparams::ProcParams &params,
                        const ExportOptions &opts)
{
    if (opts.intent == RenderIntent::SCENE_LINEAR) {
        return;
    }
    auto p = art::engine::ImageIOManager::getInstance()->getSaveProfile(
        opts.format);
    if (p) {
        p->applyTo(params);
    }
}


int runExportJob(art::engine::ProcessingJob *job, const ExportOptions &opts,
                 const Glib::ustring &outfile,
                 art::engine::ProgressListener *pl, int &w, int &h,
                 art::engine::ExportAuditInfo *auditOut,
                 std::string *errorOut)
{
    if (!job) {
        if (errorOut) {
            *errorOut = "impossible to create the processing job";
        }
        return 1;
    }

    ExportAuditInfo localAudit;
    ExportAuditInfo *audit = auditOut ? auditOut : &localAudit;
    *audit = ExportAuditInfo();

    // Single boundary: enforce opts.intent on the job and validate writer +
    // output profile compatibility before processing begins.
    job->setRenderIntent(opts.intent);
    job->setExportAuditOut(audit);

    auto *impl = static_cast<ProcessingJobImpl *>(job);
    std::string valErr;
    if (!validateExportOptions(opts, impl->pparams, valErr)) {
        audit->errorCode = "unsupported_intent";
        audit->errorMessage = valErr;
        if (errorOut) {
            *errorOut = valErr;
        }
        ProcessingJob::destroy(job);
        return 1;
    }

    int errorCode = 0;
    art::engine::IImagefloat *img =
        art::engine::processImage(job, errorCode, pl);
    if (!img) {
        if (errorOut) {
            if (!audit->errorMessage.empty()) {
                *errorOut = audit->errorMessage;
            } else if (!audit->errorCode.empty()) {
                *errorOut = audit->errorCode;
            }
        }
        return 1;
    }
    w = img->getWidth();
    h = img->getHeight();

    if (opts.format == "jpg") {
        errorCode = img->saveAsJPEG(outfile, opts.jpegQuality, opts.jpegSubSamp);
    } else if (opts.format == "tif") {
        errorCode = img->saveAsTIFF(outfile, opts.bits, opts.isFloat,
                                    opts.tiffUncompressed);
    } else if (opts.format == "png") {
        errorCode = img->saveAsPNG(outfile, opts.bits);
    } else {
        errorCode = art::engine::ImageIOManager::getInstance()->save(
                        img, opts.format, outfile, nullptr)
                        ? 0
                        : 1;
    }
    img->free();
    if (errorCode) {
        if (errorOut) {
            *errorOut = "failure in saving to " + outfile.raw();
        }
        return 2;
    }
    return 0;
}

}} // namespace art::engine
