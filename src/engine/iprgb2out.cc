/* -*- C++ -*-
 *  This file is part of ART.
 *
 *  Copyright (c) 2004-2010 Gabor Horvath <hgabor@rawtherapee.com>
 *  Copyright (c) 2017-2025 Alberto Griggio <alberto.griggio@gmail.com>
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
#include "../gui/options.h"
#include "alignedbuffer.h"
#include "color.h"
#include "curves.h"
#include "iccmatrices.h"
#include "iccstore.h"
#include "improcfun.h"
#include "ipprintprojection.h"
#include "rtengine.h"
#include "settings.h"
#include <glibmm.h>
#include <map>
#include <mutex>

#define BENCHMARK
#include "StopWatch.h"

namespace art { namespace engine {

extern const Settings *settings;

namespace {

inline void copyAndClampLine(const float *src, unsigned char *dst, const int W,
                             bool scale = true)
{
    if (scale) {
        for (int j = 0; j < W * 3; ++j) {
            dst[j] = uint16ToUint8Rounded(CLIP(src[j] * MAXVALF));
        }
    } else {
        for (int j = 0; j < W * 3; ++j) {
            dst[j] = uint16ToUint8Rounded(CLIP(src[j]));
        }
    }
}

inline void copyAndClamp(Imagefloat *src, unsigned char *dst,
                         const float rgb_xyz[3][3], bool multiThread)
{
    src->setMode(Imagefloat::Mode::XYZ, multiThread);

    const int W = src->getWidth();
    const int H = src->getHeight();

#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 16) if (multiThread)
#endif
    for (int i = 0; i < H; ++i) {
        float *rx = src->r.ptrs[i];
        float *ry = src->g.ptrs[i];
        float *rz = src->b.ptrs[i];

        int ix = i * 3 * W;

        float R, G, B;
        float x_, y_, z_;

        for (int j = 0; j < W; ++j) {
            x_ = rx[j];
            y_ = ry[j];
            z_ = rz[j];
            Color::xyz2rgb(x_, y_, z_, R, G, B, rgb_xyz);

            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(R)]);
            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(G)]);
            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(B)]);
        }
    }
}

/* Like copyAndClamp(), for an image that is already in RGB mode in the
 * working space gamma2curve expects: no round trip through XYZ */
inline void copyAndClampRGB(Imagefloat *src, unsigned char *dst,
                            bool multiThread)
{
    src->syncCpu();

    const int W = src->getWidth();
    const int H = src->getHeight();

#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 16) if (multiThread)
#endif
    for (int i = 0; i < H; ++i) {
        const float *rr = src->r.ptrs[i];
        const float *rg = src->g.ptrs[i];
        const float *rb = src->b.ptrs[i];

        int ix = i * 3 * W;
        for (int j = 0; j < W; ++j) {
            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(rr[j])]);
            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(rg[j])]);
            dst[ix++] = uint16ToUint8Rounded(Color::gamma2curve[CLIP(rb[j])]);
        }
    }
}

/* cmsDetectDestinationBlackPoint() takes tens of milliseconds, and it used to
 * be called every time an ARTOutputProfile was built, i.e. on each
 * rgb2out()/rgb2monitor() (several times per preview update). Its answer only
 * depends on the profile and the intent, so remember it.
 *
 * For a matrix/shaper profile the black point it reports is not exactly zero
 * but numerical noise (~1e-9, and it varies from call to call), while a
 * profile that really has one is orders of magnitude above that: compare
 * with a tolerance, or the fast path is randomly refused.
 *
 * Returns true if the profile has no black point to compensate (or it cannot
 * be detected). */
bool dest_black_point_is_zero(cmsHPROFILE prof, int intent)
{
    static std::mutex mtx;
    static std::map<std::pair<cmsHPROFILE, int>, bool> cache;

    std::lock_guard<std::mutex> lock(mtx);
    const auto key = std::make_pair(prof, intent);
    const auto it = cache.find(key);
    if (it != cache.end()) {
        return it->second;
    }
    constexpr double eps = 1e-6;
    cmsCIEXYZ bp;
    const bool ret = !cmsDetectDestinationBlackPoint(&bp, prof, intent, 0) ||
                     (std::abs(bp.X) < eps && std::abs(bp.Y) < eps &&
                      std::abs(bp.Z) < eps);
    cache[key] = ret;
    return ret;
}

bool isValidRgbOutputProfile(cmsHPROFILE prof)
{
    if (!prof) {
        return false;
    }
    if (cmsGetColorSpace(prof) != cmsSigRgbData) {
        return false;
    }
    const cmsProfileClassSignature cls = cmsGetDeviceClass(prof);
    return cls == cmsSigDisplayClass || cls == cmsSigOutputClass ||
           cls == cmsSigInputClass || cls == cmsSigColorSpaceClass;
}

bool isProvablySRGBEquivalent(cmsHPROFILE prof, cmsHPROFILE srgbProf)
{
    if (!prof) {
        return false;
    }
    if (srgbProf && prof == srgbProf) {
        return true;
    }
    if (cmsGetColorSpace(prof) != cmsSigRgbData) {
        return false;
    }
    Mat33<float> m;
    float g = 0.f, s = 0.f;
    if (!ICCStore::getProfileMatrix(prof, m) ||
        !ICCStore::getProfileParametricTRC(prof, g, s)) {
        return false;
    }
    if (std::abs(g - 2.4f) > 1e-2f || std::abs(s - 12.9231f) > 0.1f) {
        return false;
    }
    for (int r = 0; r < 3; ++r) {
        for (int c = 0; c < 3; ++c) {
            if (std::abs(m[r][c] - xyz_sRGB[r][c]) > 2e-3f) {
                return false;
            }
        }
    }
    return true;
}

inline uint64_t copyAndClampWithGamut(Imagefloat *src, unsigned char *dst,
                                      const DestGamutCompressor &dgc,
                                      bool multiThread)
{
    src->setMode(Imagefloat::Mode::RGB, multiThread);
    src->syncCpu();

    const int W = src->getWidth();
    const int H = src->getHeight();
    uint64_t affected = 0;

#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
    {
        uint64_t locAffected = 0;
#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
        for (int i = 0; i < H; ++i) {
            const float *rr = src->r.ptrs[i];
            const float *rg = src->g.ptrs[i];
            const float *rb = src->b.ptrs[i];

            int ix = i * 3 * W;
            for (int j = 0; j < W; ++j) {
                const float inW[3] = {rr[j] / 65535.f, rg[j] / 65535.f,
                                      rb[j] / 65535.f};
                float c[3];
                if (dgc.mapWorkingToDest(inW, c)) {
                    ++locAffected;
                }
                dst[ix++] = uint16ToUint8Rounded(
                    Color::gamma2curve[CLIP(c[0] * 65535.f)]);
                dst[ix++] = uint16ToUint8Rounded(
                    Color::gamma2curve[CLIP(c[1] * 65535.f)]);
                dst[ix++] = uint16ToUint8Rounded(
                    Color::gamma2curve[CLIP(c[2] * 65535.f)]);
            }
        }
#ifdef _OPENMP
#pragma omp atomic
#endif
        affected += locAffected;
    }
    return affected;
}

class ARTOutputProfile {
public:
    ARTOutputProfile(cmsHPROFILE prof,
                     const procparams::ColorManagementParams &icm,
                     const Glib::ustring &colorspace, int lutsz,
                     bool usePrintGamutComp = false)
        : mode_(MODE_INVALID), tc_(nullptr), lutsz_(lutsz),
          factor_(float(lutsz - 1))
    {
        auto ws = ICCStore::getInstance()->workingSpaceMatrix(colorspace);
        Mat33<float> m, mi;
        float g = 0, s = 0;
        if (ICCStore::getProfileMatrix(prof, m) &&
            ICCStore::getProfileParametricTRC(prof, g, s) && inverse(m, mi) &&
            (!icm.outputBPC ||
             dest_black_point_is_zero(prof, int(icm.outputIntent)))) {
            if (g == -2) {
                mode_ = MODE_PQ;
            } else if (g == -1) {
                mode_ = MODE_HLG;
            } else if (g == 1 && s == 0) {
                mode_ = MODE_LINEAR;
            } else {
                mode_ = MODE_GAMMA;
                LMCSToneCurveParams params;
                Color::compute_LCMS_tone_curve_params(g, s, params);
                auto tc = cmsBuildParametricToneCurve(0, 5, &params[0]);
                if (tc) {
                    tc_ = cmsReverseToneCurve(tc);
                    cmsFreeToneCurve(tc);
                }
                if (!tc_) {
                    mode_ = MODE_INVALID;
                }
            }
            if (usePrintGamutComp && dgc_.init(prof, icm, colorspace)) {
                matrix_ = dgc_.workToDestMatrix();
            } else {
                matrix_ = dot_product(mi, ws);
            }
        }
        if (mode_ != MODE_INVALID && lutsz_ > 0) {
            compute_lut();
        }
    }

    ~ARTOutputProfile()
    {
        if (tc_) {
            cmsFreeToneCurve(tc_);
        }
    }

    operator bool() const { return mode_ != MODE_INVALID; }

    // true if encoding with this profile and decoding with its own curve
    // gives back the input (PQ and HLG are not handled)
    bool is_gamma_or_linear() const
    {
        return mode_ == MODE_GAMMA || mode_ == MODE_LINEAR;
    }

    const Mat33<float> &matrix() const { return matrix_; }
    bool gamutCompressorActive() const { return dgc_.valid(); }

    uint64_t operator()(const Imagefloat *src, Imagefloat *dst,
                        bool multiThread)
    {
        const int W = src->getWidth();
        const int H = src->getHeight();
        uint64_t affected = 0;

#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
        {
            uint64_t locAffected = 0;
            Vec3<float> rgb;
#ifdef _OPENMP
#pragma omp for
#endif
            for (int y = 0; y < H; ++y) {
                for (int x = 0; x < W; ++x) {
                    rgb[0] = src->r(y, x) / 65535.f;
                    rgb[1] = src->g(y, x) / 65535.f;
                    rgb[2] = src->b(y, x) / 65535.f;

                    rgb = dot_product(matrix_, rgb);
                    if (dgc_.valid() &&
                        dgc_.mapLinearDest(rgb[0], rgb[1], rgb[2])) {
                        ++locAffected;
                    }

                    for (int i = 0; i < 3; ++i) {
                        if (lutsz_ > 0 && rgb[i] <= 1.f) {
                            rgb[i] = lut_[rgb[i] * factor_];
                        } else {
                            rgb[i] = eval(rgb[i]);
                        }
                    }

                    dst->r(y, x) = rgb[0] * 65535.f;
                    dst->g(y, x) = rgb[1] * 65535.f;
                    dst->b(y, x) = rgb[2] * 65535.f;
                }
            }
#ifdef _OPENMP
#pragma omp atomic
#endif
            affected += locAffected;
        }
        return affected;
    }

    uint64_t operator()(const float *src, float *dst, int W)
    {
        Vec3<float> rgb;
        const int W3 = W * 3;
        uint64_t affected = 0;
        for (int x = 0; x < W3; x += 3) {
            rgb[0] = src[x];
            rgb[1] = src[x + 1];
            rgb[2] = src[x + 2];

            rgb = dot_product(matrix_, rgb);
            if (dgc_.valid() && dgc_.mapLinearDest(rgb[0], rgb[1], rgb[2])) {
                ++affected;
            }

            for (int i = 0; i < 3; ++i) {
                if (lutsz_ > 0 && rgb[i] <= 1.f) {
                    rgb[i] = lut_[rgb[i] * factor_];
                } else {
                    rgb[i] = eval(rgb[i]);
                }
            }

            dst[x] = rgb[0];
            dst[x + 1] = rgb[1];
            dst[x + 2] = rgb[2];
        }
        return affected;
    }

private:
    float eval(float x)
    {
        switch (mode_) {
        case MODE_LINEAR:
            return x;
        case MODE_PQ:
            return Color::eval_PQ_curve(x, true);
        case MODE_HLG:
            return Color::eval_HLG_curve(x, true);
        default: // MODE_GAMMA
            return cmsEvalToneCurveFloat(tc_, x);
        }
    }

    void compute_lut()
    {
        lut_(lutsz_);
        for (int i = 0; i < lutsz_; ++i) {
            float x = float(i) / float(lutsz_ - 1);
            float y = eval(x);
            lut_[i] = y;
        }
    }

    enum Mode { MODE_INVALID, MODE_LINEAR, MODE_GAMMA, MODE_HLG, MODE_PQ };
    Mode mode_;
    Mat33<float> matrix_;
    DestGamutCompressor dgc_;
    cmsToneCurve *tc_;
    const int lutsz_;
    const float factor_;
    LUTf lut_;
};

} // namespace

void ImProcFunctions::rgb2monitor(Imagefloat *img, Image8 *image,
                                  bool bypass_out)
{
    //    BENCHFUN
    Imagefloat *inimg = img;
    const bool projActive = printProjectionApplied_;

    if (monitorTransform) {
        // Design §4.2 / P1 B / P2 #14: With (none) output profile and active
        // print projection on a characterized RGB monitor, target the monitor
        // profile directly ONLY when printer soft-proofing is off and the
        // direct matrix path implements the active monitor intent (RI_RELATIVE).
        if (projActive && !bypass_out && !monitorSoftProofing_ &&
            monitorIntent_ == RI_RELATIVE &&
            params->icm.outputProfile ==
                procparams::ColorManagementParams::NoProfileString &&
            isValidRgbOutputProfile(monitor)) {
            procparams::ColorManagementParams monIcm = params->icm;
            monIcm.outputIntent = monitorIntent_;
            monIcm.outputBPC = settings->monitorBPC;
            ARTOutputProfile monOp(monitor, monIcm, img->colorSpace(), 256,
                                   true);
            if (static_cast<bool>(monOp)) {
                img->setMode(Imagefloat::Mode::RGB, multiThread);
                img->syncCpu();
                float wsMat[3][3] = {};
                if (gamutWarning) {
                    TMatrix wsm = ICCStore::getInstance()->workingSpaceMatrix(
                        img->colorSpace());
                    for (int r = 0; r < 3; ++r) {
                        for (int c = 0; c < 3; ++c) {
                            wsMat[r][c] = float(wsm[r][c]);
                        }
                    }
                }
                const int W = img->getWidth();
                const int H = img->getHeight();
                image->allocate(W, H);
                unsigned char *data = image->data;
                uint64_t affectedPixels = 0;
#ifdef _OPENMP
#pragma omp parallel firstprivate(img, data, W, H) if (multiThread)
#endif
                {
                    uint64_t locAffected = 0;
                    AlignedBuffer<float> pBuf(3 * W);
                    AlignedBuffer<float> mBuf(3 * W);
                    AlignedBuffer<float> gwBuf1;
                    AlignedBuffer<float> gwBuf2;
                    AlignedBuffer<float> gwSrcBuf;
                    if (gamutWarning) {
                        gwSrcBuf.resize(3 * W);
                        gwBuf1.resize(3 * W);
                        gwBuf2.resize(3 * W);
                    }
                    float *buffer = pBuf.data;
                    float *outbuffer = mBuf.data;
                    float *gwbuffer = gwSrcBuf.data;
#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
                    for (int i = 0; i < H; ++i) {
                        const int ix = i * 3 * W;
                        float *rr = img->r(i);
                        float *rg = img->g(i);
                        float *rb = img->b(i);
                        if (gamutWarning) {
                            int iy = 0;
                            for (int j = 0; j < W; ++j) {
                                float L, a, b;
                                Color::rgb2lab(rr[j], rg[j], rb[j], L, a, b,
                                               wsMat);
                                gwbuffer[iy++] = L / 327.68f;
                                gwbuffer[iy++] = a / 327.68f;
                                gwbuffer[iy++] = b / 327.68f;
                            }
                        }
                        int iy = 0;
                        for (int j = 0; j < W; ++j) {
                            buffer[iy++] = rr[j] / 65535.f;
                            buffer[iy++] = rg[j] / 65535.f;
                            buffer[iy++] = rb[j] / 65535.f;
                        }
                        locAffected += monOp(buffer, outbuffer, W);
                        copyAndClampLine(outbuffer, data + ix, W);
                        if (gamutWarning) {
                            gamutWarning->markLine(image, i, gwSrcBuf.data,
                                                   gwBuf1.data, gwBuf2.data);
                        }
                    }
#ifdef _OPENMP
#pragma omp atomic
#endif
                    affectedPixels += locAffected;
                }
                const uint64_t totalPixels =
                    static_cast<uint64_t>(W) * static_cast<uint64_t>(H);
                printProjectionGamutCompressorActive_ =
                    monOp.gamutCompressorActive();
                printProjectionGamutCompressed_ = (affectedPixels > 0);
                printProjectionGamutAffectedFrac_ =
                    (totalPixels > 0)
                        ? (static_cast<double>(affectedPixels) /
                           static_cast<double>(totalPixels))
                        : 0.0;
                printProjectionGamutPath_ = monOp.gamutCompressorActive()
                                                ? "matrix_radial_monitor"
                                                : "icc_only_monitor";
                return;
            }
        }

        std::unique_ptr<Imagefloat> del_img;
        std::unique_ptr<ARTOutputProfile> fused;
        if (monitorFast && !bypass_out && !gamutWarning && !projActive) {
            // skip the intermediate output-space image, see
            // MonitorMatrixTransform::from_linear()
            const cmsHPROFILE oprof =
                ICCStore::getInstance()->getProfile(params->icm.outputProfile);
            if (oprof) {
                img->setMode(Imagefloat::Mode::RGB, multiThread);
                std::unique_ptr<ARTOutputProfile> op(new ARTOutputProfile(
                    oprof, params->icm, img->colorSpace(), 0));
                if (static_cast<bool>(*op) && op->is_gamma_or_linear()) {
                    img->syncCpu();
                    fused = std::move(op);
                }
            }
        }
        if (fused) {
            // img is already in RGB mode
        } else if (!bypass_out) {
            img = rgb2out(img, params->icm);
            if (!img) {
                return;
            }
            del_img.reset(img);
            img->setMode(Imagefloat::Mode::RGB, multiThread);
        } else {
            img->setMode(Imagefloat::Mode::LAB, multiThread);
        }
        if (gamutWarning) {
            inimg->setMode(Imagefloat::Mode::LAB, multiThread);
        }

        const int W = img->getWidth();
        const int H = img->getHeight();
        image->allocate(W, H);
        unsigned char *data = image->data;

        // cmsDoTransform is relatively expensive
#ifdef _OPENMP
#pragma omp parallel firstprivate(img, data, W, H) if (multiThread)
#endif
        {
            AlignedBuffer<float> pBuf(3 * W);
            AlignedBuffer<float> mBuf(3 * W);

            AlignedBuffer<float> gwBuf1;
            AlignedBuffer<float> gwBuf2;
            AlignedBuffer<float> gwSrcBuf;

            if (gamutWarning) {
                gwSrcBuf.resize(3 * W);
                gwBuf1.resize(3 * W);
                gwBuf2.resize(3 * W);
            }

            float *buffer = pBuf.data;
            float *outbuffer = mBuf.data;
            float *gwbuffer = gwSrcBuf.data;

#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif

            for (int i = 0; i < H; i++) {

                const int ix = i * 3 * W;
                int iy = 0;

                if (gamutWarning) {
                    float *rL = inimg->g(i);
                    float *ra = inimg->r(i);
                    float *rb = inimg->b(i);

                    for (int j = 0; j < W; j++) {
                        gwbuffer[iy++] = rL[j] / 327.68f;
                        gwbuffer[iy++] = ra[j] / 327.68f;
                        gwbuffer[iy++] = rb[j] / 327.68f;
                    }
                }

                iy = 0;
                if (!bypass_out) {
                    float *rr = img->r(i);
                    float *rg = img->g(i);
                    float *rb = img->b(i);

                    for (int j = 0; j < W; j++) {
                        buffer[iy++] = rr[j] / 65535.f;
                        buffer[iy++] = rg[j] / 65535.f;
                        buffer[iy++] = rb[j] / 65535.f;
                    }
                } else {
                    float *rL = inimg->g(i);
                    float *ra = inimg->r(i);
                    float *rb = inimg->b(i);

                    for (int j = 0; j < W; j++) {
                        buffer[iy++] = rL[j] / 327.68f;
                        buffer[iy++] = ra[j] / 327.68f;
                        buffer[iy++] = rb[j] / 327.68f;
                    }
                }

                if (fused) {
                    monitorFast->from_linear(buffer, fused->matrix(), outbuffer,
                                             W);
                } else if (monitorFast && !bypass_out) {
                    (*monitorFast)(buffer, outbuffer, W);
                } else {
                    cmsDoTransform(monitorTransform, buffer, outbuffer, W);
                }
                copyAndClampLine(outbuffer, data + ix, W);

                if (gamutWarning) {
                    gamutWarning->markLine(image, i, gwSrcBuf.data, gwBuf1.data,
                                           gwBuf2.data);
                }
            }
        } // End of parallelization
    } else {
        if (projActive) {
            // P2 #14: With no monitor profile active, simulate the requested
            // output profile first before converting to fallback sRGB display.
            const bool hasExplicitOutput =
                !params->icm.outputProfile.empty() &&
                params->icm.outputProfile !=
                    procparams::ColorManagementParams::NoICMString &&
                params->icm.outputProfile !=
                    procparams::ColorManagementParams::NoProfileString;
            if (hasExplicitOutput) {
                std::unique_ptr<Imagefloat> outImg(rgb2out(img, params->icm));
                if (!outImg) {
                    return;
                }
                outImg->setMode(Imagefloat::Mode::RGB, multiThread);
                outImg->syncCpu();
                const int W = outImg->getWidth();
                const int H = outImg->getHeight();
                cmsHPROFILE oprof = ICCStore::getInstance()->getProfile(
                    params->icm.outputProfile);
                cmsHPROFILE srgbProf =
                    ICCStore::getInstance()->getsRGBProfile();
                cmsHTRANSFORM hToSrgb = nullptr;
                if (isValidRgbOutputProfile(oprof) && srgbProf) {
                    cmsUInt32Number flags =
                        cmsFLAGS_NOOPTIMIZE | cmsFLAGS_NOCACHE |
                        cmsFLAGS_BLACKPOINTCOMPENSATION;
                    lcmsMutex->lock();
                    hToSrgb = cmsCreateTransform(oprof, TYPE_RGB_FLT, srgbProf,
                                                 TYPE_RGB_FLT, RI_RELATIVE,
                                                 flags);
                    lcmsMutex->unlock();
                }

                if (!hToSrgb && !isProvablySRGBEquivalent(oprof, srgbProf)) {
                    printProjectionFailed_ = true;
                    printProjectionErrorCode_ = "invalid_output_profile";
                    printProjectionError_ =
                        "invalid_output_profile: failed to create output-to-sRGB "
                        "display transform for \"" +
                        params->icm.outputProfile.raw() + "\"";
                    return;
                }

                image->allocate(W, H);
                unsigned char *data = image->data;

#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
                {
                    AlignedBuffer<float> inBuf(3 * W);
                    AlignedBuffer<float> outBuf(3 * W);
                    float *ib = inBuf.data;
                    float *ob = outBuf.data;
#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
                    for (int i = 0; i < H; ++i) {
                        const int ix = i * 3 * W;
                        float *rr = outImg->r(i);
                        float *rg = outImg->g(i);
                        float *rb = outImg->b(i);
                        int iy = 0;
                        for (int j = 0; j < W; ++j) {
                            ib[iy++] = rr[j] / 65535.f;
                            ib[iy++] = rg[j] / 65535.f;
                            ib[iy++] = rb[j] / 65535.f;
                        }
                        if (hToSrgb) {
                            cmsDoTransform(hToSrgb, ib, ob, W);
                            copyAndClampLine(ob, data + ix, W);
                        } else {
                            copyAndClampLine(ib, data + ix, W);
                        }
                    }
                }
                if (hToSrgb) {
                    cmsDeleteTransform(hToSrgb);
                }
                return;
            }

            double md[3][3], ws[3][3];
            TMatrix wsm =
                ICCStore::getInstance()->workingSpaceMatrix(img->colorSpace());
            for (int r = 0; r < 3; ++r) {
                for (int c = 0; c < 3; ++c) {
                    md[r][c] = static_cast<double>(xyz_sRGB[r][c]);
                    ws[r][c] = static_cast<double>(wsm[r][c]);
                }
            }
            DestGamutCompressor dgc;
            if (dgc.initMatrix(md, ws)) {
                image->allocate(img->getWidth(), img->getHeight());
                const uint64_t affectedPixels =
                    copyAndClampWithGamut(img, image->data, dgc, multiThread);
                const uint64_t totalPixels =
                    static_cast<uint64_t>(img->getWidth()) *
                    static_cast<uint64_t>(img->getHeight());
                printProjectionGamutCompressorActive_ = true;
                printProjectionGamutCompressed_ = (affectedPixels > 0);
                printProjectionGamutAffectedFrac_ =
                    (totalPixels > 0)
                        ? (static_cast<double>(affectedPixels) /
                           static_cast<double>(totalPixels))
                        : 0.0;
                printProjectionGamutPath_ = "matrix_radial_srgb_fallback";
                return;
            }
        }
        image->allocate(img->getWidth(), img->getHeight());
        img->setMode(Imagefloat::Mode::LAB, multiThread);
        copyAndClamp(img, image->data, sRGB_xyz, multiThread);
    }
}

Image8 *ImProcFunctions::rgb2out(Imagefloat *img, int cx, int cy, int cw,
                                 int ch,
                                 const procparams::ColorManagementParams &icm,
                                 bool consider_histogram_settings)
{
    if (cx < 0) {
        cx = 0;
    }

    if (cy < 0) {
        cy = 0;
    }

    const int W = img->getWidth();
    const int H = img->getHeight();

    if (cx + cw > W) {
        cw = W - cx;
    }

    if (cy + ch > H) {
        ch = H - cy;
    }

    Image8 *image = new Image8(cw, ch);
    Glib::ustring profile;

    cmsHPROFILE oprof = nullptr;

    if (settings->HistogramWorking && consider_histogram_settings) {
        profile = icm.workingProfile;
    } else {
        profile = icm.outputProfile;

        if (icm.outputProfile.empty() ||
            icm.outputProfile == ColorManagementParams::NoICMString) {
            profile = "sRGB";
        }
        oprof = ICCStore::getInstance()->getProfile(profile);
    }

    const bool useGamutComp =
        printProjectionApplied_ &&
        !(settings->HistogramWorking && consider_histogram_settings);

    if (oprof) {
        if (!isValidRgbOutputProfile(oprof)) {
            printProjectionFailed_ = true;
            printProjectionErrorCode_ = "invalid_output_profile";
            printProjectionError_ =
                "invalid_output_profile: output profile \"" + profile.raw() +
                "\" is not a compatible RGB ICC profile";
            delete image;
            return nullptr;
        }

        img->setMode(Imagefloat::Mode::RGB, true);

        cmsHTRANSFORM hTransform = nullptr;

        ARTOutputProfile op(oprof, icm, img->colorSpace(), 256, useGamutComp);

        if (!op) {
            cmsUInt32Number flags = cmsFLAGS_NOOPTIMIZE | cmsFLAGS_NOCACHE;

            if (icm.outputBPC) {
                flags |= cmsFLAGS_BLACKPOINTCOMPENSATION;
            }

            lcmsMutex->lock();
            auto iprof =
                ICCStore::getInstance()->workingSpace(img->colorSpace());
            if (iprof) {
                hTransform = cmsCreateTransform(
                    iprof, TYPE_RGB_FLT, oprof, TYPE_RGB_FLT, icm.outputIntent,
                    flags); // NOCACHE is important for thread safety
            }
            lcmsMutex->unlock();

            if (!hTransform) {
                printProjectionFailed_ = true;
                printProjectionErrorCode_ = "invalid_output_profile";
                printProjectionError_ =
                    "invalid_output_profile: failed to create color transform "
                    "for output profile \"" +
                    profile.raw() + "\"";
                delete image;
                return nullptr;
            }
        }

        unsigned char *data = image->data;
        uint64_t affectedPixels = 0;

        // cmsDoTransform is relatively expensive
#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
        {
            uint64_t locAffected = 0;
            AlignedBuffer<float> pBuf(3 * cw);
            AlignedBuffer<float> oBuf(3 * cw);
            float *buffer = pBuf.data;
            float *outbuffer = oBuf.data;
            int condition = cy + ch;

#ifdef _OPENMP
#pragma omp for firstprivate(img) schedule(dynamic, 16)
#endif

            for (int i = cy; i < condition; i++) {
                const int ix = (i - cy) * 3 * cw;
                int iy = 0;
                float *rr = img->r(i);
                float *rg = img->g(i);
                float *rb = img->b(i);

                for (int j = cx; j < cx + cw; j++) {
                    buffer[iy++] = rr[j] / 65535.f;
                    buffer[iy++] = rg[j] / 65535.f;
                    buffer[iy++] = rb[j] / 65535.f;
                }

                if (op) {
                    locAffected += op(buffer, outbuffer, cw);
                } else {
                    cmsDoTransform(hTransform, buffer, outbuffer, cw);
                }
                copyAndClampLine(outbuffer, data + ix, cw);
            }
#ifdef _OPENMP
#pragma omp atomic
#endif
            affectedPixels += locAffected;
        } // End of parallelization

        if (hTransform) {
            cmsDeleteTransform(hTransform);
        }
        if (useGamutComp) {
            const uint64_t totalPixels =
                static_cast<uint64_t>(cw) * static_cast<uint64_t>(ch);
            const bool compActive = op && op.gamutCompressorActive();
            printProjectionGamutCompressorActive_ = compActive;
            printProjectionGamutCompressed_ = (affectedPixels > 0);
            printProjectionGamutAffectedFrac_ =
                (totalPixels > 0)
                    ? (static_cast<double>(affectedPixels) /
                       static_cast<double>(totalPixels))
                    : 0.0;
            printProjectionGamutPath_ =
                compActive ? "matrix_radial" : "icc_only";
        }
    } else {
        if (useGamutComp && !icm.outputProfile.empty() &&
            icm.outputProfile != ColorManagementParams::NoICMString &&
            icm.outputProfile != ColorManagementParams::NoProfileString) {
            printProjectionFailed_ = true;
            printProjectionErrorCode_ = "invalid_projection";
            printProjectionError_ =
                "invalid_projection: unknown output profile \"" +
                icm.outputProfile.raw() + "\"";
            delete image;
            return nullptr;
        }
        if (useGamutComp &&
            (icm.outputProfile.empty() ||
             icm.outputProfile == ColorManagementParams::NoICMString)) {
            double md[3][3], ws[3][3];
            TMatrix wsm =
                ICCStore::getInstance()->workingSpaceMatrix(img->colorSpace());
            for (int r = 0; r < 3; ++r) {
                for (int c = 0; c < 3; ++c) {
                    md[r][c] = static_cast<double>(xyz_sRGB[r][c]);
                    ws[r][c] = static_cast<double>(wsm[r][c]);
                }
            }
            DestGamutCompressor dgc;
            if (dgc.initMatrix(md, ws)) {
                img->setMode(Imagefloat::Mode::RGB, multiThread);
                img->syncCpu();
                unsigned char *data = image->data;
                uint64_t affectedPixels = 0;
#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
                {
                    uint64_t locAffected = 0;
#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
                    for (int i = cy; i < cy + ch; ++i) {
                        const float *rr = img->r(i);
                        const float *rg = img->g(i);
                        const float *rb = img->b(i);
                        int ix = (i - cy) * 3 * cw;
                        for (int j = cx; j < cx + cw; ++j) {
                            const float inW[3] = {rr[j] / 65535.f,
                                                  rg[j] / 65535.f,
                                                  rb[j] / 65535.f};
                            float c[3];
                            if (dgc.mapWorkingToDest(inW, c)) {
                                ++locAffected;
                            }
                            data[ix++] = uint16ToUint8Rounded(
                                Color::gamma2curve[CLIP(c[0] * 65535.f)]);
                            data[ix++] = uint16ToUint8Rounded(
                                Color::gamma2curve[CLIP(c[1] * 65535.f)]);
                            data[ix++] = uint16ToUint8Rounded(
                                Color::gamma2curve[CLIP(c[2] * 65535.f)]);
                        }
                    }
#ifdef _OPENMP
#pragma omp atomic
#endif
                    affectedPixels += locAffected;
                }
                const uint64_t totalPixels =
                    static_cast<uint64_t>(cw) * static_cast<uint64_t>(ch);
                printProjectionGamutCompressorActive_ = true;
                printProjectionGamutCompressed_ = (affectedPixels > 0);
                printProjectionGamutAffectedFrac_ =
                    (totalPixels > 0)
                        ? (static_cast<double>(affectedPixels) /
                           static_cast<double>(totalPixels))
                        : 0.0;
                printProjectionGamutPath_ = "matrix_radial_srgb_fallback";
                return image;
            }
        }
        const auto xyz_rgb =
            ICCStore::getInstance()->workingSpaceInverseMatrix(profile);
        if (img->mode() == Imagefloat::Mode::RGB &&
            img->colorSpace() == profile) {
            copyAndClampRGB(img, image->data, multiThread);
        } else {
            copyAndClamp(img, image->data, xyz_rgb, multiThread);
        }
    }

    return image;
}

Imagefloat *
ImProcFunctions::rgb2out(Imagefloat *img,
                         const procparams::ColorManagementParams &icm)
{
    // BENCHFUN

    constexpr int cx = 0;
    constexpr int cy = 0;
    const int cw = img->getWidth();
    const int ch = img->getHeight();
    const bool projActive = printProjectionApplied_;

    printProjectionGamutCompressorActive_ = false;
    printProjectionGamutCompressed_ = false;
    printProjectionGamutAffectedFrac_ = 0.0;
    printProjectionGamutPath_.clear();

    Imagefloat *image = new Imagefloat(cw, ch);
    cmsHPROFILE oprof = ICCStore::getInstance()->getProfile(icm.outputProfile);

    if (oprof) {
        if (!isValidRgbOutputProfile(oprof)) {
            printProjectionFailed_ = true;
            printProjectionErrorCode_ = "invalid_output_profile";
            printProjectionError_ =
                "invalid_output_profile: output profile \"" +
                icm.outputProfile.raw() +
                "\" is not a compatible RGB ICC profile";
            delete image;
            return nullptr;
        }

        img->setMode(Imagefloat::Mode::RGB, multiThread);

        ARTOutputProfile op(
            oprof, icm, img->colorSpace(),
            cur_pipeline == Pipeline::OUTPUT
                ? -1
                : (cur_pipeline == Pipeline::PREVIEW && scale == 1
                       ? 65536
                       : (cur_pipeline == Pipeline::THUMBNAIL ? 256 : 1024)),
            projActive);
        if (op) {
            const uint64_t affectedPixels = op(img, image, multiThread);
            if (projActive) {
                const uint64_t totalPixels =
                    static_cast<uint64_t>(cw) * static_cast<uint64_t>(ch);
                printProjectionGamutCompressorActive_ =
                    op.gamutCompressorActive();
                printProjectionGamutCompressed_ = (affectedPixels > 0);
                printProjectionGamutAffectedFrac_ =
                    (totalPixels > 0)
                        ? (static_cast<double>(affectedPixels) /
                           static_cast<double>(totalPixels))
                        : 0.0;
                printProjectionGamutPath_ =
                    op.gamutCompressorActive() ? "matrix_radial" : "icc_only";
            }
        } else {
            cmsUInt32Number flags = cmsFLAGS_NOOPTIMIZE | cmsFLAGS_NOCACHE;

            if (icm.outputBPC) {
                flags |= cmsFLAGS_BLACKPOINTCOMPENSATION;
            }

            lcmsMutex->lock();
            cmsHPROFILE iprof =
                ICCStore::getInstance()->workingSpace(img->colorSpace());
            cmsHTRANSFORM hTransform = nullptr;
            if (iprof) {
                hTransform = cmsCreateTransform(iprof, TYPE_RGB_FLT, oprof,
                                                TYPE_RGB_FLT, icm.outputIntent,
                                                flags);
            }
            lcmsMutex->unlock();

            if (!hTransform) {
                printProjectionFailed_ = true;
                printProjectionErrorCode_ = "invalid_output_profile";
                printProjectionError_ =
                    "invalid_output_profile: failed to create color transform "
                    "for output profile \"" +
                    icm.outputProfile.raw() + "\"";
                delete image;
                return nullptr;
            }

            image->ExecCMSTransform(hTransform, img, multiThread);
            cmsDeleteTransform(hTransform);
            if (projActive) {
                printProjectionGamutCompressorActive_ = false;
                printProjectionGamutCompressed_ = false;
                printProjectionGamutAffectedFrac_ = 0.0;
                printProjectionGamutPath_ = "icc_only";
            }
        }
    } else if (icm.outputProfile !=
               procparams::ColorManagementParams::NoProfileString) {
        if (projActive && !icm.outputProfile.empty() &&
            icm.outputProfile !=
                procparams::ColorManagementParams::NoICMString) {
            printProjectionFailed_ = true;
            printProjectionErrorCode_ = "invalid_projection";
            printProjectionError_ =
                "invalid_projection: unknown output profile \"" +
                icm.outputProfile.raw() + "\"";
            delete image;
            return nullptr;
        }
        if (projActive) {
            double md[3][3], ws[3][3];
            TMatrix wsm =
                ICCStore::getInstance()->workingSpaceMatrix(img->colorSpace());
            for (int r = 0; r < 3; ++r) {
                for (int c = 0; c < 3; ++c) {
                    md[r][c] = static_cast<double>(xyz_sRGB[r][c]);
                    ws[r][c] = static_cast<double>(wsm[r][c]);
                }
            }
            DestGamutCompressor dgc;
            if (dgc.initMatrix(md, ws)) {
                img->setMode(Imagefloat::Mode::RGB, multiThread);
                img->syncCpu();
                uint64_t affectedPixels = 0;
#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
                {
                    uint64_t locAffected = 0;
#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
                    for (int i = cy; i < cy + ch; i++) {
                        for (int j = cx; j < cx + cw; j++) {
                            const float inW[3] = {img->r(i, j) / 65535.f,
                                                  img->g(i, j) / 65535.f,
                                                  img->b(i, j) / 65535.f};
                            float c[3];
                            if (dgc.mapWorkingToDest(inW, c)) {
                                ++locAffected;
                            }
                            image->r(i - cy, j - cx) =
                                Color::gamma2curve[CLIP(c[0] * 65535.f)];
                            image->g(i - cy, j - cx) =
                                Color::gamma2curve[CLIP(c[1] * 65535.f)];
                            image->b(i - cy, j - cx) =
                                Color::gamma2curve[CLIP(c[2] * 65535.f)];
                        }
                    }
#ifdef _OPENMP
#pragma omp atomic
#endif
                    affectedPixels += locAffected;
                }
                const uint64_t totalPixels =
                    static_cast<uint64_t>(cw) * static_cast<uint64_t>(ch);
                printProjectionGamutCompressorActive_ = true;
                printProjectionGamutCompressed_ = (affectedPixels > 0);
                printProjectionGamutAffectedFrac_ =
                    (totalPixels > 0)
                        ? (static_cast<double>(affectedPixels) /
                           static_cast<double>(totalPixels))
                        : 0.0;
                printProjectionGamutPath_ = "matrix_radial_srgb_fallback";
                return image;
            }
        }
        img->setMode(Imagefloat::Mode::XYZ, multiThread);

#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 16) if (multiThread)
#endif
        for (int i = cy; i < cy + ch; i++) {
            float R, G, B;

            for (int j = cx; j < cx + cw; j++) {
                float x_ = img->r(i, j);
                float y_ = img->g(i, j);
                float z_ = img->b(i, j);

                Color::xyz2srgb(x_, y_, z_, R, G, B);

                image->r(i - cy, j - cx) = Color::gamma2curve[CLIP(R)];
                image->g(i - cy, j - cx) = Color::gamma2curve[CLIP(G)];
                image->b(i - cy, j - cx) = Color::gamma2curve[CLIP(B)];
            }
        }
    } else {
        img->copyTo(image);
        image->setMode(Imagefloat::Mode::RGB, multiThread);
        if (projActive) {
            printProjectionGamutCompressorActive_ = false;
            printProjectionGamutCompressed_ = false;
            printProjectionGamutAffectedFrac_ = 0.0;
            printProjectionGamutPath_ = "none_untagged";
        }
    }

    return image;
}

}} // namespace art::engine
