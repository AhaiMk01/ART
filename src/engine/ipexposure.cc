/* -*- C++ -*-
 *
 *  This file is part of ART.
 *
 *  Copyright (c) 2019-2026 Alberto Griggio <alberto.griggio@gmail.com>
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
// extracted and datapted from ImProcFunctions::rgbProc (improcfun.cc) of
// RawTherapee

#include "color.h"
#include "curves.h"
#include "improcfun.h"

namespace art { namespace engine {

void ImProcFunctions::expcomp(Imagefloat *img,
                              const procparams::ExposureParams *expparams)
{
    const bool sceneExposure = !expparams;
    if (!expparams) {
        expparams = &params->exposure;
    }

    if (!expparams->enabled) {
        return;
    }

    // Neutral exposure leaves NamiColor's signed buffer untouched. Older
    // profiles retain their explicit exposure/black-adjustment zero floor.
    if (sceneExposure && params->filmNegative.enabled &&
        params->filmNegative.method ==
            procparams::FilmNegativeParams::Method::NAMICOLOR &&
        expparams->expcomp == 0.0 && expparams->black == 0.0) {
        return;
    }

    /* The loop below writes img's planes directly, and ImProcFunctions::denoise
     * calls this outside the apply() funnel -- after RGB_denoise and
     * finalSmoothing, which on the GPU path leave the image device-resident.
     * setMode() is not a sync point: it returns early when the mode already
     * matches (imagefloat.cc:655), which is exactly the case here, so without
     * this the -expcomp that undoes the pre-denoise brightening lands on stale
     * CPU planes and is discarded by the next download. */
    img->syncCpuForWrite();

    img->setMode(Imagefloat::Mode::RGB, multiThread);

    const float exp_scale = pow(2.f, expparams->expcomp);
    const float black = expparams->black * 2000.f;
    const bool preserveRange =
        sceneExposure &&
        params->filmNegative.enabled &&
        params->filmNegative.method ==
            procparams::FilmNegativeParams::Method::NAMICOLOR &&
        params->filmNegative.preserveRange;
#ifdef ART_SIMD
    vfloat exp_scalev = F2V(exp_scale);
    vfloat blackv = F2V(black);
#endif

    const int W = img->getWidth();
    const int H = img->getHeight();

    float **chan[3] = {img->r.ptrs, img->g.ptrs, img->b.ptrs};

#ifdef _OPENMP
#pragma omp parallel for if (multiThread)
#endif
    for (int y = 0; y < H; ++y) {
        int x = 0;
#ifdef ART_SIMD
        for (; x < W - 3; x += 4) {
            for (int c = 0; c < 3; ++c) {
                vfloat v = LVF(chan[c][y][x]);
                v = v * exp_scalev - blackv;
                STVF(chan[c][y][x],
                     preserveRange ? v : vmaxf(v, ZEROV));
            }
        }
#endif
        for (; x < W; ++x) {
            for (int c = 0; c < 3; ++c) {
                float &v = chan[c][y][x];
                v = v * exp_scale - black;
                if (!preserveRange) {
                    v = std::max(v, 0.f);
                }
            }
        }
    }
}

void ImProcFunctions::exposure(Imagefloat *img) { expcomp(img, nullptr); }

}} // namespace art::engine
