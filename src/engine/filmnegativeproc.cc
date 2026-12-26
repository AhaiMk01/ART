/* -*- C++ -*-
 *  This file is part of ART.
 *
 *  Copyright (c) 2019 Alberto Romei <aldrop8@gmail.com>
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
 *  along with ART.  If not, see <https://www.gnu.org/licenses/>.
 */
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <limits>
#include <locale>
#include <sstream>
#include <vector>

#include <glib.h>
#include <glib/gstdio.h>
#include <glibmm/fileutils.h>

#include "color.h"
#include "coord.h"
#include "iccstore.h"
#include "image8.h"
#include "imagefloat.h"
#include "imageio.h"
#include "improccoordinator.h"
#include "improcfun.h"
#include "ipprintprojection.h"
#include "linalgebra.h"
#include "opthelper.h"
#include "pixelsmap.h"
#include "procparams.h"
#include "rawimage.h"
#include "rawimagesource.h"
#include "rt_algo.h"
#include "rt_math.h"
#include "rtengine.h"
#include "settings.h"
#include "sleef.h"
#include "../utils/multilangmgr.h"
#if defined(WIN32) || defined(_WIN32)
#  ifndef WIN32_LEAN_AND_MEAN
#    define WIN32_LEAN_AND_MEAN
#  endif
#  ifndef NOMINMAX
#    define NOMINMAX
#  endif
#  ifndef NOGDI
#    define NOGDI
#  endif
#  include <windows.h>
#else
#  include <cerrno>
#  include <fcntl.h>
#  include <unistd.h>
#endif

namespace art { namespace engine {

extern const Settings *settings;

namespace {
using art::engine::Color;
using art::engine::ColorTemp;
using art::engine::Coord2D;
using art::engine::ICCStore;
using art::engine::Imagefloat;
using art::engine::ImageSource;
using art::engine::settings;
using art::engine::TMatrix;
using art::engine::procparams::ColorManagementParams;
using art::engine::procparams::FilmNegativeParams;
using art::engine::procparams::RAWParams;

struct SpotRGB {
    float r;
    float g;
    float b;
};

Coord2D translateCoord(art::engine::ImProcFunctions &ipf, int fw, int fh, int x,
                       int y)
{
    const std::vector<Coord2D> points = {Coord2D(x, y)};

    std::vector<Coord2D> red;
    std::vector<Coord2D> green;
    std::vector<Coord2D> blue;
    ipf.transCoord(fw, fh, points, red, green, blue);

    return green[0];
}

void getSpotAvgMax(ImageSource *imgsrc, ColorTemp currWB,
                   const art::engine::procparams::ProcParams &params, Coord2D p,
                   int tr, int spotSize, SpotSpace space, SpotRGB &avg,
                   SpotRGB &max, art::engine::gpu::Context *ctx,
                   SpotRGB *sd = nullptr)
{
    int x1 = MAX(0, (int)p.x - spotSize / 2);
    int y1 = MAX(0, (int)p.y - spotSize / 2);
    PreviewProps pp(x1, y1, spotSize, spotSize, 1);

    if (settings->verbose) {
        printf("Spot: %d,%d   %d,%d\n", x1, y1, x1 + spotSize / 2,
               y1 + spotSize / 2);
    }

    art::engine::Imagefloat spotImg(spotSize, spotSize);
    const ColorTemp readWB =
        (space == SpotSpace::INPUT && imgsrc->isRAW()) ? ColorTemp() : currWB;
    imgsrc->getImage(readWB, tr, &spotImg, pp, params.exposure, params.raw);

    auto avgMax = [spotSize, &spotImg, sd](SpotRGB &avgOut,
                                           SpotRGB &maxOut) -> void {
        avgOut = {};
        maxOut = {};
        double sq[3] = {0.0, 0.0, 0.0};

        for (int i = 0; i < spotSize; ++i) {
            for (int j = 0; j < spotSize; ++j) {
                float r = spotImg.r(i, j);
                float g = spotImg.g(i, j);
                float b = spotImg.b(i, j);

                avgOut.r += r;
                avgOut.g += g;
                avgOut.b += b;
                maxOut.r = MAX(maxOut.r, r);
                maxOut.g = MAX(maxOut.g, g);
                maxOut.b = MAX(maxOut.b, b);
                sq[0] += double(r) * r;
                sq[1] += double(g) * g;
                sq[2] += double(b) * b;
            }
        }

        avgOut.r /= (spotSize * spotSize);
        avgOut.g /= (spotSize * spotSize);
        avgOut.b /= (spotSize * spotSize);
        if (sd) {
            // standard deviation of the pixels of the square (before the
            // clip of the average below)
            const double n = double(spotSize) * spotSize;
            const float m[3] = {avgOut.r, avgOut.g, avgOut.b};
            float s[3];
            for (int c = 0; c < 3; ++c) {
                s[c] = float(
                    std::sqrt(std::max(0.0, sq[c] / n - double(m[c]) * m[c])));
            }
            *sd = {s[0], s[1], s[2]};
        }
    };

    if (space == SpotSpace::INPUT) {
        if (!imgsrc->isRAW()) {
            imgsrc->linearizeInputTRC(&spotImg, params.icm);
        }
        avgMax(avg, max);
    } else {
        // Convert spot image to current working space
        imgsrc->convertColorSpace(&spotImg, params.icm, currWB);
        avgMax(avg, max);
    }

    // Clip away zeroes or negative numbers, you never know
    avg.r = MAX(avg.r, 1.f);
    avg.g = MAX(avg.g, 1.f);
    avg.b = MAX(avg.b, 1.f);

    if (settings->verbose) {
        printf("Average Spot RGB: %f,%f,%f\n", avg.r, avg.g, avg.b);
    }
}

enum class SourceTransfer { UNPROFILED_SCAN, RAW, PROFILED };

SourceTransfer sourceTransfer(bool isRaw, const ColorManagementParams &icm,
                              const std::string &resolvedTRC)
{
    if (isRaw || resolvedTRC == "raw_linear") {
        return SourceTransfer::RAW;
    }
    if (!resolvedTRC.empty()) {
        return resolvedTRC == "none" ? SourceTransfer::UNPROFILED_SCAN
                                     : SourceTransfer::PROFILED;
    }
    if (icm.inputProfile == ColorManagementParams::NoProfileString) {
        return SourceTransfer::UNPROFILED_SCAN;
    }
    return SourceTransfer::PROFILED;
}

void filmNegError(ProgressListener *pl, const Glib::ustring &msg)
{
    std::cerr << msg << "\n";
    if (pl) {
        pl->error(msg);
    }
}

// Unity is a no-op. A non-unity override is applied only for an explicitly
// unprofiled non-RAW scan. Otherwise the density inversion must not run.
bool resolveInputGamma(const FilmNegativeParams &params, SourceTransfer src,
                       ProgressListener *pl, float &gamma)
{
    if (params.inputGamma == 1.0) {
        gamma = 1.f;
        return true;
    }
    if (src == SourceTransfer::UNPROFILED_SCAN) {
        gamma = static_cast<float>(params.inputGamma);
        return true;
    }
    const char *key = src == SourceTransfer::RAW
                          ? "TP_FILMNEGATIVE_ERR_INPUT_GAMMA_RAW"
                          : "TP_FILMNEGATIVE_ERR_INPUT_GAMMA_PROFILED";
    filmNegError(pl, Glib::ustring::compose(art::utils::M(key),
                                            params.inputGamma));
    return false;
}

// Always writes linear RGB (0..65535).
bool activeDensityMatrix(const FilmNegativeParams &params,
                         const ColorManagementParams &icm, ProgressListener *pl,
                         const Glib::ustring &sourceId, float M[9])
{
    using Preset = FilmNegativeParams::MatrixPreset;
    std::array<double, 9> coeffs = FilmNegativeParams::identityMatrix();
    if (params.matrixPreset == Preset::STATUS_M_REFERENCE) {
        coeffs = FilmNegativeParams::statusMReferenceMatrix();
    } else if (params.matrixPreset == Preset::CUSTOM) {
        coeffs = params.matrix;
    }
    const double kMaxFloat =
        static_cast<double>(std::numeric_limits<float>::max());
    for (int i = 0; i < 9; ++i) {
        if (!std::isfinite(coeffs[i]) || std::fabs(coeffs[i]) > kMaxFloat) {
            filmNegError(pl, art::utils::M(
                                 "TP_FILMNEGATIVE_ERR_MATRIX_NONFINITE"));
            return false;
        }
        M[i] = static_cast<float>(coeffs[i]);
    }
    if (params.matrixPreset == Preset::IDENTITY) {
        return true;
    }
    if (params.matrixBasis.empty()) {
        filmNegError(pl, art::utils::M(
                             "TP_FILMNEGATIVE_ERR_MATRIX_BASIS_EMPTY"));
        return false;
    }
    Glib::ustring message;
    if (FilmNegativeParams::matrixBasisMatches(
            params.matrixBasis, params.colorSpace, icm, params.inputGamma,
            sourceId, message)) {
        return true;
    }
    filmNegError(pl, message);
    return false;
}

void leaveUnconverted(Imagefloat *input, Imagefloat *output)
{
    // Preserve the input on a validation failure; drivers abort processing.
    if (input != output) {
        input->copyTo(output);
    }
}

// Shared with the render path so a basis bound by one matches the other.
Glib::ustring filmNegSourceId(const std::string &camera)
{
    return camera.empty() ? Glib::ustring("Unknown") : Glib::ustring(camera);
}

// Flare is a transmission fraction subtracted before the log; reject values
// that are not a plausible veiling-light level instead of rendering garbage.
bool validFlare(const FilmNegativeParams &params, ProgressListener *pl)
{
    bool ok = true;
    for (int c = 0; c < 3 && ok; ++c) {
        ok = std::isfinite(params.flare[c]) && params.flare[c] >= 0.0 &&
             params.flare[c] <= 0.5;
    }
    if (!ok) {
        filmNegError(pl, art::utils::M("TP_FILMNEGATIVE_ERR_FLARE"));
    }
    return ok;
}

// Monotonic piecewise-cubic Hermite interpolation (Fritsch-Carlson / Butland,
// matching SciPy PchipInterpolator) with linear endpoint extrapolation.
class PchipCurve {
public:
    bool active() const { return x_.size() >= 2; }

    bool init(const std::vector<double> &flatKnots)
    {
        x_.clear();
        y_.clear();
        m_.clear();
        if (flatKnots.empty()) {
            return true;
        }
        if (flatKnots.size() < 4 || (flatKnots.size() % 2) != 0) {
            return false;
        }
        const size_t n = flatKnots.size() / 2;
        x_.resize(n);
        y_.resize(n);
        m_.resize(n, 0.0);
        for (size_t i = 0; i < n; ++i) {
            const double xi = flatKnots[2 * i];
            const double yi = flatKnots[2 * i + 1];
            if (!std::isfinite(xi) || !std::isfinite(yi)) {
                return false;
            }
            if (i > 0 && !(xi > x_[i - 1])) {
                return false;
            }
            x_[i] = xi;
            y_[i] = yi;
        }

        std::vector<double> h(n - 1);
        std::vector<double> d(n - 1);
        for (size_t k = 0; k < n - 1; ++k) {
            h[k] = x_[k + 1] - x_[k];
            if (!std::isfinite(h[k]) || !(h[k] > 0.0)) {
                return false;
            }
            d[k] = (y_[k + 1] - y_[k]) / h[k];
            if (!std::isfinite(d[k])) {
                return false;
            }
        }

        if (n == 2) {
            m_[0] = m_[1] = d[0];
            return std::isfinite(m_[0]);
        }

        auto sameSignNonZero = [](double a, double b) -> bool {
            return (a > 0.0 && b > 0.0) || (a < 0.0 && b < 0.0);
        };

        for (size_t k = 1; k < n - 1; ++k) {
            if (!sameSignNonZero(d[k - 1], d[k])) {
                m_[k] = 0.0;
            } else {
                const double w1 = 2.0 * h[k] + h[k - 1];
                const double w2 = h[k] + 2.0 * h[k - 1];
                const double denom = w1 / d[k - 1] + w2 / d[k];
                if (!std::isfinite(w1) || !std::isfinite(w2) ||
                    !std::isfinite(denom) || denom == 0.0) {
                    return false;
                }
                m_[k] = (w1 + w2) / denom;
            }
        }

        auto edgeSlope = [&sameSignNonZero](double h0, double h1, double d0,
                                            double d1) -> double {
            double s = ((2.0 * h0 + h1) * d0 - h0 * d1) / (h0 + h1);
            if (!sameSignNonZero(s, d0)) {
                s = 0.0;
            } else if (!sameSignNonZero(d0, d1) &&
                       std::fabs(s) > std::fabs(3.0 * d0)) {
                s = 3.0 * d0;
            }
            return s;
        };

        m_[0] = edgeSlope(h[0], h[1], d[0], d[1]);
        m_[n - 1] = edgeSlope(h[n - 2], h[n - 3], d[n - 2], d[n - 3]);
        for (size_t i = 0; i < n; ++i) {
            if (!std::isfinite(m_[i])) {
                return false;
            }
        }
        return true;
    }

    double eval(double xv) const
    {
        const size_t n = x_.size();
        if (xv <= x_[0]) {
            return y_[0] + m_[0] * (xv - x_[0]);
        }
        if (xv >= x_[n - 1]) {
            return y_[n - 1] + m_[n - 1] * (xv - x_[n - 1]);
        }
        auto it = std::upper_bound(x_.begin(), x_.end(), xv);
        size_t k = static_cast<size_t>(it - x_.begin()) - 1;
        if (k >= n - 1) {
            k = n - 2;
        }
        const double hk = x_[k + 1] - x_[k];
        const double t = (xv - x_[k]) / hk;
        const double t2 = t * t;
        const double t3 = t2 * t;
        const double h00 = 2.0 * t3 - 3.0 * t2 + 1.0;
        const double h10 = t3 - 2.0 * t2 + t;
        const double h01 = -2.0 * t3 + 3.0 * t2;
        const double h11 = t3 - t2;
        return h00 * y_[k] + h10 * hk * m_[k] + h01 * y_[k + 1] +
               h11 * hk * m_[k + 1];
    }

private:
    std::vector<double> x_;
    std::vector<double> y_;
    std::vector<double> m_;
};

// NamiColor 3.1 log-channel alignment (Wavechaser/HikariDragon, GPL-3.0),
// upgraded with per-channel PCHIP H&D sensitometric curves, open-domain /
// luminance-preserving black modes, and scene-referred 3x3 colorimetric matrix.
bool doProcessNamiColor(Imagefloat *input, Imagefloat *output,
                        const FilmNegativeParams &params,
                        const ColorManagementParams &icm, SourceTransfer src,
                        ProgressListener *pl, const float matrix[9],
                        std::vector<uint8_t> *floorHitMask)
{
    const bool negative =
        params.filmType == FilmNegativeParams::FilmType::NEGATIVE;
    double denominator[3], shift[3];
    bool valid = std::isfinite(params.namicolorInputGain) &&
                 (!negative || params.namicolorInputGain > 0.0) &&
                 std::isfinite(params.namicolorMasterGain) &&
                 std::isfinite(params.namicolorMasterShift) &&
                 std::isfinite(params.inputGamma) && params.inputGamma > 0.0 &&
                 std::isfinite(params.transmissionFloor) &&
                 params.transmissionFloor > 0.0 &&
                 std::isfinite(params.cineonReferenceWhite) &&
                 params.cineonReferenceWhite > 0.0;
    if (!validFlare(params, pl)) {
        leaveUnconverted(input, output);
        return false;
    }
    for (int c = 0; c < 3; ++c) {
        denominator[c] = 1.0 - params.namicolorGain[c] -
                         params.namicolorMasterGain + params.namicolorBlack[c];
        shift[c] = params.namicolorShift[c] + params.namicolorMasterShift +
                   params.namicolorBlack[c];
        valid = valid && std::isfinite(params.namicolorGain[c]) &&
                std::isfinite(params.namicolorBlack[c]) &&
                std::isfinite(params.namicolorShift[c]) &&
                std::isfinite(denominator[c]) && denominator[c] > 0.0 &&
                std::isfinite(shift[c]);
    }
    for (int i = 0; i < 9 && valid; ++i) {
        valid = std::isfinite(params.colorMatrix[i]);
    }
    PchipCurve hdPchip[3];
    for (int c = 0; c < 3 && valid; ++c) {
        valid = hdPchip[c].init(params.hdCurve[c]);
    }
    if (!valid) {
        filmNegError(pl, art::utils::M("TP_FILMNEGATIVE_ERR_NAMICOLOR_PARAMS"));
        leaveUnconverted(input, output);
        return false;
    }
    double inverseDenominator[3];
    for (int c = 0; c < 3; ++c) {
        inverseDenominator[c] = 1.0 / denominator[c];
        if (!std::isfinite(inverseDenominator[c])) {
            filmNegError(pl, art::utils::M("TP_FILMNEGATIVE_ERR_NAMICOLOR_PARAMS"));
            leaveUnconverted(input, output);
            return false;
        }
    }
    float inputGamma = 1.f;
    if (!resolveInputGamma(params, src, pl, inputGamma)) {
        leaveUnconverted(input, output);
        return false;
    }
    input->syncCpu();
    output->syncCpuForWrite();

    const int height = input->getHeight();
    const int width = input->getWidth();
    if (floorHitMask) {
        floorHitMask->assign(size_t(width) * height, 0);
    }

    // Legacy: q' = (q + a) / (1 + a), a = 93/1023 (q = 0 -> 85.25 codes,
    //   since 1023 * (93/1023) / (1 + 93/1023) = 93 / (1116/1023) = 85.25).
    // CODE95: q' = lo + (1 - lo) q, lo = 95/1023 (q = 0 -> code 95).
    // Both map q = 1 to code 1023.
    const bool anchor95 =
        params.namicolorFitBaseAnchor ==
        FilmNegativeParams::FitBaseAnchor::CODE95;
    const double lift =
        !params.namicolorFitBase ? 0.0 : anchor95 ? 0.0 : 93.0 / 1023.0;
    const double inverseLiftScale = 1.0 / (1.0 + lift);
    const double fitLo =
        (params.namicolorFitBase && anchor95) ? 95.0 / 1023.0 : 0.0;

    bool applyMask = false;
    for (int i = 0; i < 9; ++i) {
        if (matrix[i] != (i % 4 == 0 ? 1.f : 0.f)) {
            applyMask = true;
            break;
        }
    }
    bool applyColorMatrix = false;
    for (int i = 0; i < 9; ++i) {
        if (params.colorMatrix[i] != (i % 4 == 0 ? 1.0 : 0.0)) {
            applyColorMatrix = true;
            break;
        }
    }
    const double cm[9] = {
        params.colorMatrix[0], params.colorMatrix[1], params.colorMatrix[2],
        params.colorMatrix[3], params.colorMatrix[4], params.colorMatrix[5],
        params.colorMatrix[6], params.colorMatrix[7], params.colorMatrix[8]};

    const bool hasHD[3] = {hdPchip[0].active(), hdPchip[1].active(),
                           hdPchip[2].active()};

    // Exact working-space linear luminance Y-row (normalized so sum == 1.0
    // for exact zero at neutral Y == c0).
    double lumW[3] = {0.2126729, 0.7151521, 0.0721750};
    if (params.blackMode == FilmNegativeParams::BlackMode::LUMINANCE_BLACK) {
        TMatrix ws =
            ICCStore::getInstance()->workingSpaceMatrix(icm.workingProfile);
        const double w0 = ws[1][0];
        const double w1 = ws[1][1];
        const double w2 = ws[1][2];
        const double wsum = w0 + w1 + w2;
        if (wsum > 0.0 && std::isfinite(wsum)) {
            lumW[0] = w0 / wsum;
            lumW[1] = w1 / wsum;
            lumW[2] = 1.0 - lumW[0] - lumW[1];
        }
    }

    constexpr double kCineonSpan = (685.0 - 95.0) / 300.0;
    static const double kCineonB = std::pow(10.0, -kCineonSpan);
    static const double kLn10 = std::log(10.0);
    const double W = params.cineonReferenceWhite;
    const double c0 = W * kCineonB / (1.0 - kCineonB);
    const double densityPivot = 0.7;
    const double log16 = std::log10(16.0);
    const double tFloor = params.transmissionFloor;
    const auto blackMode = params.blackMode;
    const double kMaxFloat =
        static_cast<double>(std::numeric_limits<float>::max());

    int nonFiniteCount = 0;
#ifdef _OPENMP
    #pragma omp parallel for reduction(+:nonFiniteCount)
#endif
    for (int row = 0; row < height; ++row) {
        const float *in[3] = {input->r(row), input->g(row), input->b(row)};
        float *out[3] = {output->r(row), output->g(row), output->b(row)};
        uint8_t *maskRow =
            floorHitMask ? (floorHitMask->data() + size_t(row) * width)
                         : nullptr;
        for (int col = 0; col < width; ++col) {
            double t[3];
            double D[3];
            uint8_t floorBits = 0;
            bool finite = true;
            for (int c = 0; c < 3; ++c) {
                double tc = static_cast<double>(in[c][col]) / 65535.0;
                if (!std::isfinite(tc)) {
                    finite = false;
                    break;
                }
                if (inputGamma != 1.f) {
                    tc = std::copysign(std::pow(std::fabs(tc), inputGamma), tc);
                }
                tc -= params.flare[c];
                if (tc <= tFloor) {
                    floorBits |= static_cast<uint8_t>(1u << c);
                    tc = tFloor;
                }
                t[c] = tc;
                D[c] = -std::log10(tc);
            }
            if (maskRow) {
                maskRow[col] = floorBits;
            }
            if (!finite) {
                ++nonFiniteCount;
                continue;
            }

            double dAna[3];
            if (applyMask) {
                const double cd0 = D[0] - densityPivot;
                const double cd1 = D[1] - densityPivot;
                const double cd2 = D[2] - densityPivot;
                for (int c = 0; c < 3; ++c) {
                    const float *m = matrix + c * 3;
                    dAna[c] = densityPivot + m[0] * cd0 + m[1] * cd1 +
                              m[2] * cd2;
                    if (!std::isfinite(dAna[c])) {
                        finite = false;
                        break;
                    }
                }
                if (!finite) {
                    ++nonFiniteCount;
                    continue;
                }
            } else {
                dAna[0] = D[0];
                dAna[1] = D[1];
                dAna[2] = D[2];
            }

            double h[3];
            for (int c = 0; c < 3; ++c) {
                if (hasHD[c]) {
                    h[c] = (hdPchip[c].eval(dAna[c]) + shift[c]) *
                           inverseDenominator[c];
                } else {
                    double q;
                    if (applyMask) {
                        q = negative
                                ? 1.0 + params.namicolorInputGain *
                                            (dAna[c] - log16)
                                : 0.8 - params.namicolorInputGain * dAna[c];
                    } else {
                        q = negative
                                ? 1.0 - params.namicolorInputGain *
                                            std::log10(16.0 * t[c])
                                : 0.8 + params.namicolorInputGain *
                                            std::log10(t[c]);
                    }
                    q = (q + shift[c]) * inverseDenominator[c];
                    if (fitLo != 0.0) {
                        q = fitLo + (1.0 - fitLo) * q;
                    } else if (lift != 0.0) {
                        q = (q + lift) * inverseLiftScale;
                    }
                    h[c] = (1023.0 * q - 685.0) / 300.0;
                }
                if (!std::isfinite(h[c])) {
                    finite = false;
                    break;
                }
            }
            if (!finite) {
                ++nonFiniteCount;
                continue;
            }

            double eFilm[3];
            if (blackMode == FilmNegativeParams::BlackMode::OPEN_LINEAR) {
                for (int c = 0; c < 3; ++c) {
                    eFilm[c] = W * std::pow(10.0, h[c]);
                    if (!std::isfinite(eFilm[c])) {
                        finite = false;
                        break;
                    }
                }
            } else if (blackMode ==
                       FilmNegativeParams::BlackMode::LUMINANCE_BLACK) {
                double ex[3];
                double eLifted[3];
                for (int c = 0; c < 3; ++c) {
                    ex[c] = std::expm1((h[c] + kCineonSpan) * kLn10);
                    eLifted[c] = c0 * (1.0 + ex[c]);
                    if (!std::isfinite(ex[c]) || !std::isfinite(eLifted[c])) {
                        finite = false;
                        break;
                    }
                }
                if (finite) {
                    const double yMinusC0 =
                        c0 * (lumW[0] * ex[0] + lumW[1] * ex[1] +
                              lumW[2] * ex[2]);
                    const double Y = c0 + yMinusC0;
                    if (!std::isfinite(yMinusC0) || !std::isfinite(Y)) {
                        finite = false;
                    } else {
                        const double scale =
                            (yMinusC0 > 0.0 && Y > 0.0) ? (yMinusC0 / Y) : 0.0;
                        for (int c = 0; c < 3; ++c) {
                            eFilm[c] = scale * eLifted[c];
                            if (!std::isfinite(eFilm[c])) {
                                finite = false;
                                break;
                            }
                        }
                    }
                }
            } else { // CINEON_CHANNEL
                for (int c = 0; c < 3; ++c) {
                    eFilm[c] = c0 * std::expm1((h[c] + kCineonSpan) * kLn10);
                    if (!std::isfinite(eFilm[c])) {
                        finite = false;
                        break;
                    }
                }
            }
            if (!finite) {
                ++nonFiniteCount;
                continue;
            }

            double eScene[3];
            if (applyColorMatrix) {
                eScene[0] = cm[0] * eFilm[0] + cm[1] * eFilm[1] +
                            cm[2] * eFilm[2];
                eScene[1] = cm[3] * eFilm[0] + cm[4] * eFilm[1] +
                            cm[5] * eFilm[2];
                eScene[2] = cm[6] * eFilm[0] + cm[7] * eFilm[1] +
                            cm[8] * eFilm[2];
            } else {
                eScene[0] = eFilm[0];
                eScene[1] = eFilm[1];
                eScene[2] = eFilm[2];
            }

            float lin[3];
            for (int c = 0; c < 3; ++c) {
                const double scaled = eScene[c] * 65535.0;
                if (!std::isfinite(scaled) || std::fabs(scaled) > kMaxFloat) {
                    finite = false;
                    break;
                }
                lin[c] = static_cast<float>(scaled);
            }
            if (!finite) {
                ++nonFiniteCount;
                continue;
            }
            out[0][col] = lin[0];
            out[1][col] = lin[1];
            out[2][col] = lin[2];
        }
    }
    if (nonFiniteCount) {
        filmNegError(pl, art::utils::M("TP_FILMNEGATIVE_ERR_NONFINITE"));
        leaveUnconverted(input, output);
        return false;
    }
    return true;
}

bool processLinearFilm(Imagefloat *input, Imagefloat *output,
                       const FilmNegativeParams &params,
                       const ColorManagementParams &icm, SourceTransfer src,
                       const std::string &resolvedTRC,
                       const Glib::ustring &sourceId, ProgressListener *pl,
                       std::vector<uint8_t> *floorHitMask)
{
    if (params.colorSpace == FilmNegativeParams::ColorSpace::INPUT) {
        if (resolvedTRC == "unsupported_icc_trc") {
            filmNegError(pl, art::utils::M(
                                 "TP_FILMNEGATIVE_ERR_UNSUPPORTED_INPUT_TRC"));
            leaveUnconverted(input, output);
            return false;
        }
        if (resolvedTRC == "ocio_profile") {
            filmNegError(pl,
                         art::utils::M("TP_FILMNEGATIVE_ERR_OCIO_INPUT_SPACE"));
            leaveUnconverted(input, output);
            return false;
        }
    }
    float matrix[9];
    if (!activeDensityMatrix(params, icm, pl, sourceId, matrix)) {
        leaveUnconverted(input, output);
        return false;
    }
    return doProcessNamiColor(input, output, params, icm, src, pl, matrix,
                              floorHitMask);
}

} // namespace

void art::engine::ImProcFunctions::filmNegativeProcess(
    Imagefloat *input, Imagefloat *output, const FilmNegativeParams &fnp,
    const RAWParams &rawParams, const ImageSource *imgsrc,
    const ColorTemp &currWB, std::vector<uint8_t> *floorHitMask)
{
    filmNegContractFailed = false;
    if (!fnp.enabled) {
        return;
    }

    const FramesMetaData *meta =
        imgsrc ? const_cast<ImageSource *>(imgsrc)->getMetaData() : nullptr;
    const std::string camera = meta ? meta->getCamera() : std::string();
    const Glib::ustring sourceId = filmNegSourceId(camera);
    const std::string resolvedTRC =
        imgsrc ? imgsrc->getResolvedInputTRC(this->params->icm) : std::string();
    const SourceTransfer src =
        sourceTransfer(imgsrc && imgsrc->isRAW(), this->params->icm,
                       resolvedTRC);
    filmNegContractFailed = !processLinearFilm(
        input, output, fnp, this->params->icm, src, resolvedTRC, sourceId,
        plistener, floorHitMask);
}

void art::engine::ImProcFunctions::filmNegativeProcess(
    art::engine::Imagefloat *input, art::engine::Imagefloat *output,
    const procparams::FilmNegativeParams &params, bool rawSource,
    const Glib::ustring &sourceId, const std::string &resolvedInputTRC,
    std::vector<uint8_t> *floorHitMask)
{
    filmNegContractFailed = false;
    if (!params.enabled) {
        return;
    }
    const SourceTransfer src =
        sourceTransfer(rawSource, this->params->icm, resolvedInputTRC);
    filmNegContractFailed = !processLinearFilm(
        input, output, params, this->params->icm, src, resolvedInputTRC,
        sourceId, plistener, floorHitMask);
}

namespace {

// the centre of the spot square (frame pixel x, y), mapped through the coarse
// transform and kept inside the frame
Coord2D spotCentre(ImProcFunctions &ipf, int fw, int fh, int x, int y,
                   int size)
{
    Coord2D p = translateCoord(ipf, fw, fh, x, y);
    if (fw >= size) {
        p.x = LIM<double>(p.x, size / 2, fw - size + size / 2);
    }
    if (fh >= size) {
        p.y = LIM<double>(p.y, size / 2, fh - size + size / 2);
    }
    return p;
}

// the average and maximum of one spot (frame pixel x, y), see sampleSpots()
void sampleSpot(ImProcFunctions &ipf, ImageSource *imgsrc,
                const ColorTemp &currWB, const ProcParams &params, int fw,
                int fh, int x, int y, int size, SpotSpace space,
                SpotSample &out)
{
    const int tr = getCoarseBitMask(params.coarse);
    const Coord2D p = spotCentre(ipf, fw, fh, x, y, size);
    SpotRGB a, m, d;
    getSpotAvgMax(imgsrc, currWB, params, p, tr, size, space, a, m,
                  ipf.getGPUContext(), &d);
    out.x = x;
    out.y = y;
    out.avg[0] = a.r;
    out.avg[1] = a.g;
    out.avg[2] = a.b;
    out.max[0] = m.r;
    out.max[1] = m.g;
    out.max[2] = m.b;
    out.sd[0] = d.r;
    out.sd[1] = d.g;
    out.sd[2] = d.b;
}

} // namespace

SpotStatus checkSpots(int fw, int fh, const SpotRequest &req,
                      SpotResult &res)
{
    res.width = fw;
    res.height = fh;
    res.error.clear();
    if (req.size < 1 || req.size > 256) {
        res.error = "spot size must be from 1 to 256";
        return SpotStatus::FAILED;
    }
    if (req.size > fw || req.size > fh) {
        res.error = "spot size " + std::to_string(req.size) +
                    " exceeds the frame " + std::to_string(fw) + "x" +
                    std::to_string(fh);
        return SpotStatus::OUT_OF_FRAME;
    }
    for (auto &p : req.pos) {
        if (p.first < 0 || p.first >= fw || p.second < 0 || p.second >= fh) {
            res.error = "spot (" + std::to_string(p.first) + "," +
                        std::to_string(p.second) + ") is outside the frame " +
                        std::to_string(fw) + "x" + std::to_string(fh);
            return SpotStatus::OUT_OF_FRAME;
        }
    }
    return SpotStatus::OK;
}

// the CONVERTED spots, defined below
SpotStatus sampleSpotsStage(ImProcFunctions &ipf, ImageSource *imgsrc,
                            const ColorTemp &currWB, const ProcParams &params,
                            int fw, int fh, const SpotRequest &req,
                            SpotResult &res);

SpotStatus sampleSpots(ImProcFunctions &ipf, ImageSource *imgsrc,
                       const ColorTemp &currWB, const ProcParams &params,
                       int fw, int fh, const SpotRequest &req, SpotResult &res)
{
    res.spots.clear();
    res.stage = req.stage;
    SpotStatus st = checkSpots(fw, fh, req, res);
    if (st != SpotStatus::OK) {
        return st;
    }
    if (req.stage != SpotStage::SOURCE) {
        return sampleSpotsStage(ipf, imgsrc, currWB, params, fw, fh, req, res);
    }
    if (req.space == SpotSpace::INPUT && imgsrc && !imgsrc->isRAW()) {
        const std::string resolvedTRC =
            imgsrc->getResolvedInputTRC(params.icm);
        if (resolvedTRC == "unsupported_icc_trc") {
            res.error =
                art::utils::M("TP_FILMNEGATIVE_ERR_UNSUPPORTED_INPUT_TRC").raw();
            return SpotStatus::FAILED;
        }
        if (resolvedTRC == "ocio_profile") {
            res.error =
                art::utils::M("TP_FILMNEGATIVE_ERR_OCIO_INPUT_SPACE").raw();
            return SpotStatus::FAILED;
        }
    }
    for (auto &p : req.pos) {
        SpotSample s;
        sampleSpot(ipf, imgsrc, currWB, params, fw, fh, p.first, p.second,
                   req.size, req.space, s);
        res.spots.push_back(s);
    }
    return SpotStatus::OK;
}

namespace {

const char *stageName(SpotStage s)
{
    switch (s) {
    case SpotStage::CONVERTED:
        return "converted";
    case SpotStage::PROJECTION_INPUT:
        return "projection_input";
    case SpotStage::PROJECTED:
        return "projected";
    case SpotStage::SOURCE:
    default:
        return "source";
    }
}

void jstr(std::ostream &o, const std::string &s)
{
    o << '"';
    for (unsigned char ch : s) {
        if (ch == '"' || ch == '\\') {
            o << '\\' << char(ch);
        } else if (ch >= 0x20) {
            o << char(ch);
        }
    }
    o << '"';
}

const char *stageUnit(SpotStage)
{
    return "linear_65535";
}

// JSON has no NaN/Inf
void jnum(std::ostream &o, double v)
{
    if (std::isfinite(v)) {
        o << v;
    } else {
        o << "null";
    }
}

} // namespace

std::string spotResultJson(const SpotResult &res)
{
    std::ostringstream o;
    o.imbue(std::locale::classic());
    o.precision(9);
    o << "{\"stage\":\"" << stageName(res.stage) << "\",\"unit\":\""
      << stageUnit(res.stage) << "\"";
    if (res.stage != SpotStage::SOURCE) {
        o << ",\"film\":\"" << res.film << "\",\"w\":";
        jnum(o, res.w);
    }
    o << ",\"width\":" << res.width << ",\"height\":" << res.height
      << ",\"spots\":[";
    for (size_t i = 0; i < res.spots.size(); ++i) {
        const SpotSample &s = res.spots[i];
        o << (i ? "," : "") << "{\"x\":" << s.x << ",\"y\":" << s.y
          << ",\"avg\":[";
        for (int c = 0; c < 3; ++c) {
            o << (c ? "," : "");
            jnum(o, s.avg[c]);
        }
        o << "],\"max\":[";
        for (int c = 0; c < 3; ++c) {
            o << (c ? "," : "");
            jnum(o, s.max[c]);
        }
        o << "],\"sd\":[";
        for (int c = 0; c < 3; ++c) {
            o << (c ? "," : "");
            jnum(o, s.sd[c]);
        }
        o << "]}";
    }
    o << "]}";
    return o.str();
}

SpotStatus art::engine::ImProcCoordinator::sampleSpots(const SpotRequest &req,
                                                       SpotResult &res)
{
    art::utils::MyMutex::MyLock lock(mProcessing);

    if (!imgsrc || fw <= 0 || fh <= 0) {
        return SpotStatus::NOT_READY;
    }
    return art::engine::sampleSpots(ipf, imgsrc, currWB, params, fw, fh, req,
                                    res);
}

// ----------------- stage observation (CONVERTED) -----------------

namespace {

const char *filmStageName(const ProcParams &p)
{
    return p.filmNegative.enabled ? "namicolor" : "disabled";
}

// Brings `img` to the CONVERTED stage, matching ImageProcessor::stage_denoise():
// - FilmNegative disabled: convertColorSpace to linear working space.
// - FilmNegative enabled + WORKING: convertColorSpace -> filmNegativeProcess.
// - FilmNegative enabled + INPUT:
//     non-RAW: linearizeInputTRC (TRC only, no matrix) -> filmNegativeProcess
//              (do NOT push positive back through input ICC TRC!).
//     RAW:     getImage(ColorTemp()) already gave linear sensor RGB ->
//              filmNegativeProcess (no camera WB/matrix before or after).
bool convertToStage(ImageSource *imgsrc, const ColorTemp &currWB,
                    const ProcParams &params, Imagefloat *img,
                    std::string &err)
{
    const FilmNegativeParams &fnp = params.filmNegative;
    if (!fnp.enabled) {
        imgsrc->convertColorSpace(img, params.icm, currWB);
        return true;
    }
    if (fnp.colorSpace == FilmNegativeParams::ColorSpace::WORKING) {
        imgsrc->convertColorSpace(img, params.icm, currWB);
    } else if (!imgsrc->isRAW()) {
        imgsrc->linearizeInputTRC(img, params.icm);
    }
    ImProcFunctions ipf(&params, true);
    ipf.filmNegativeProcess(img, img, fnp, params.raw, imgsrc, currWB);
    if (ipf.filmNegativeContractFailed()) {
        err = "the film negative conversion failed (see the message above)";
        return false;
    }
    return true;
}

} // namespace

SpotStatus sampleSpotsStage(ImProcFunctions &ipf, ImageSource *imgsrc,
                            const ColorTemp &currWB, const ProcParams &params,
                            int fw, int fh, const SpotRequest &req,
                            SpotResult &res)
{
    res.film = filmStageName(params);
    res.w = params.filmNegative.cineonReferenceWhite;
    const int tr = getCoarseBitMask(params.coarse);
    const int size = req.size;
    const bool rawInputMode =
        params.filmNegative.enabled &&
        params.filmNegative.colorSpace ==
            FilmNegativeParams::ColorSpace::INPUT &&
        imgsrc->isRAW();
    const ColorTemp readWB = rawInputMode ? ColorTemp() : currWB;
    for (auto &pos : req.pos) {
        const Coord2D p = spotCentre(ipf, fw, fh, pos.first, pos.second, size);
        const int x1 = MAX(0, (int)p.x - size / 2);
        const int y1 = MAX(0, (int)p.y - size / 2);
        PreviewProps pp(x1, y1, size, size, 1);
        Imagefloat spotImg(size, size);
        imgsrc->getImage(readWB, tr, &spotImg, pp, params.exposure,
                         params.raw);
        if (!convertToStage(imgsrc, currWB, params, &spotImg, res.error)) {
            return SpotStatus::FAILED;
        }
        double sum[3] = {0, 0, 0};
        double sq[3] = {0, 0, 0};
        double mx[3] = {-std::numeric_limits<double>::infinity(),
                        -std::numeric_limits<double>::infinity(),
                        -std::numeric_limits<double>::infinity()};
        for (int i = 0; i < size; ++i) {
            const float *ch[3] = {spotImg.r(i), spotImg.g(i), spotImg.b(i)};
            for (int j = 0; j < size; ++j) {
                for (int c = 0; c < 3; ++c) {
                    const double v = ch[c][j];
                    if (!std::isfinite(v)) {
                        res.error = "the spot at " +
                                    std::to_string(pos.first) + "," +
                                    std::to_string(pos.second) +
                                    " has non-finite values at this stage";
                        return SpotStatus::FAILED;
                    }
                    sum[c] += v;
                    sq[c] += v * v;
                    mx[c] = std::max(mx[c], v);
                }
            }
        }
        SpotSample s;
        s.x = pos.first;
        s.y = pos.second;
        for (int c = 0; c < 3; ++c) {
            const double n = double(size) * size;
            const double mean = sum[c] / n;
            s.avg[c] = static_cast<float>(mean);
            s.max[c] = static_cast<float>(mx[c]);
            s.sd[c] = static_cast<float>(
                std::sqrt(std::max(0.0, sq[c] / n - mean * mean)));
        }
        res.spots.push_back(s);
    }
    return SpotStatus::OK;
}

namespace {

void channelStats(const std::vector<float> &v, double lo, double hi, int bins,
                  StageChannelStats &out)
{
    out = StageChannelStats();
    out.hist.assign(bins, 0);
    std::vector<float> fin;
    fin.reserve(v.size());
    double sum = 0.0;
    double mn = std::numeric_limits<double>::infinity();
    double mx = -std::numeric_limits<double>::infinity();
    long long negCount = 0;
    long long aboveOneCount = 0;
    for (float f : v) {
        if (!std::isfinite(f)) {
            ++out.nonfinite;
            continue;
        }
        const double d = f;
        fin.push_back(f);
        sum += d;
        mn = std::min(mn, d);
        mx = std::max(mx, d);
        if (d < 0.0) {
            ++negCount;
        }
        if (d > 65535.0) {
            ++aboveOneCount;
        }
        if (d < lo) {
            ++out.below;
        } else if (d > hi) {
            ++out.above;
        } else {
            int b = static_cast<int>((d - lo) / (hi - lo) * bins);
            ++out.hist[std::min(std::max(b, 0), bins - 1)];
        }
    }
    const double nan = std::numeric_limits<double>::quiet_NaN();
    if (fin.empty()) {
        out.min = out.max = out.mean = out.p01 = out.p50 = out.p99 = nan;
        out.negativeFrac = 0.0;
        out.aboveOneFrac = 0.0;
        return;
    }
    out.min = mn;
    out.max = mx;
    out.mean = sum / fin.size();
    out.negativeFrac = double(negCount) / double(fin.size());
    out.aboveOneFrac = double(aboveOneCount) / double(fin.size());
    // nearest rank over the finite values (out of range ones included)
    auto pct = [&fin](double q) -> double {
        const size_t k = static_cast<size_t>(q * (fin.size() - 1) + 0.5);
        std::nth_element(fin.begin(), fin.begin() + k, fin.end());
        return fin[k];
    };
    out.p01 = pct(0.01);
    out.p50 = pct(0.50);
    out.p99 = pct(0.99);
}

bool claimExclusivePreviewPath(const std::string &path, std::string &error)
{
#if defined(WIN32) || defined(_WIN32)
    gunichar2 *w =
        g_utf8_to_utf16(path.c_str(), -1, nullptr, nullptr, nullptr);
    if (!w) {
        error = "cannot write the stage image " + path;
        return false;
    }
    HANDLE h = CreateFileW(
        reinterpret_cast<const wchar_t *>(w),
        GENERIC_WRITE,
        0,
        nullptr,
        CREATE_NEW,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
        nullptr);
    const DWORD lastErr = GetLastError();
    g_free(w);
    if (h == INVALID_HANDLE_VALUE) {
        if (lastErr == ERROR_FILE_EXISTS || lastErr == ERROR_ALREADY_EXISTS) {
            error = path + " already exists (use --overwrite)";
        } else {
            error = "cannot write the stage image " + path;
        }
        return false;
    }
    CloseHandle(h);
    return true;
#else
    int flags = O_CREAT | O_EXCL | O_WRONLY;
#  ifdef O_CLOEXEC
    flags |= O_CLOEXEC;
#  endif
    const int fd = ::open(path.c_str(), flags, 0666);
    if (fd < 0) {
        if (errno == EEXIST) {
            error = path + " already exists (use --overwrite)";
        } else {
            error = "cannot write the stage image " + path;
        }
        return false;
    }
    ::close(fd);
    return true;
#endif
}

} // namespace

bool filmStageStats(Imagefloat *img, const ProcParams &params,
                    const StageStatsRequest &req, StageStatsResult &res,
                    const std::vector<uint8_t> *floorHitMask)
{
    res = StageStatsResult();
    res.stage = req.stage;
    res.bins = req.bins;
    res.film = filmStageName(params);
    if (req.stage != SpotStage::CONVERTED) {
        res.error = "the stage must be converted";
        return false;
    }
    if (req.bins < 2 || req.bins > 1024 || req.maxsize < 0) {
        res.error = "bins must be from 2 to 1024 and maxsize >= 0";
        return false;
    }
    if (req.hasRegion &&
        !(std::isfinite(req.x0) && std::isfinite(req.y0) &&
          std::isfinite(req.x1) && std::isfinite(req.y1) && req.x0 >= 0 &&
          req.y0 >= 0 && req.x1 <= 1 && req.y1 <= 1 && req.x0 < req.x1 &&
          req.y0 < req.y1)) {
        res.error = "the region must satisfy 0 <= x0 < x1 <= 1 and "
                    "0 <= y0 < y1 <= 1";
        return false;
    }
    if (!req.imagePath.empty() && !req.overwritePreview &&
        (Glib::file_test(req.imagePath, Glib::FILE_TEST_EXISTS) ||
         Glib::file_test(req.imagePath, Glib::FILE_TEST_IS_SYMLINK))) {
        res.error = req.imagePath + " already exists (use --overwrite)";
        return false;
    }
    res.w = params.filmNegative.cineonReferenceWhite;
    res.lo = -6553.5;
    res.hi = 131070.0;

    img->syncCpu();
    const int iw = img->getWidth();
    const int ih = img->getHeight();
    // the crop, as stage_finish() applies it (after coarse rotation)
    int cx = 0, cy = 0, cw = iw, ch = ih;
    if (params.crop.enabled) {
        cx = std::max(0, std::min(params.crop.x, iw - 1));
        cy = std::max(0, std::min(params.crop.y, ih - 1));
        cw = std::max(1, std::min(params.crop.w, iw - cx));
        ch = std::max(1, std::min(params.crop.h, ih - cy));
    }
    res.sourceWidth = cw;
    res.sourceHeight = ch;
    int rx0 = cx, ry0 = cy, rx1 = cx + cw, ry1 = cy + ch;
    if (req.hasRegion) {
        rx0 = cx + static_cast<int>(std::floor(req.x0 * cw));
        ry0 = cy + static_cast<int>(std::floor(req.y0 * ch));
        rx1 = cx + static_cast<int>(std::ceil(req.x1 * cw));
        ry1 = cy + static_cast<int>(std::ceil(req.y1 * ch));
        rx0 = std::min(rx0, cx + cw - 1);
        ry0 = std::min(ry0, cy + ch - 1);
        rx1 = std::max(rx0 + 1, std::min(rx1, cx + cw));
        ry1 = std::max(ry0 + 1, std::min(ry1, cy + ch));
    }
    const int sw = rx1 - rx0;
    const int sh = ry1 - ry0;
    int ow = sw, oh = sh;
    const int longest = std::max(sw, sh);
    if (req.maxsize > 0 && longest > req.maxsize) {
        const double s = double(req.maxsize) / longest;
        ow = std::max(
            1, std::min(sw, static_cast<int>(std::floor(sw * s + 0.5))));
        oh = std::max(
            1, std::min(sh, static_cast<int>(std::floor(sh * s + 0.5))));
    }
    res.width = ow;
    res.height = oh;

    // box average, in linear light
    Imagefloat ds(ow, oh);
    ds.syncCpuForWrite();
#ifdef _OPENMP
#pragma omp parallel for
#endif
    for (int oy = 0; oy < oh; ++oy) {
        const int ya = ry0 + static_cast<int>(int64_t(oy) * sh / oh);
        const int yb = std::max(
            ya + 1, ry0 + static_cast<int>(int64_t(oy + 1) * sh / oh));
        for (int ox = 0; ox < ow; ++ox) {
            const int xa = rx0 + static_cast<int>(int64_t(ox) * sw / ow);
            const int xb = std::max(
                xa + 1, rx0 + static_cast<int>(int64_t(ox + 1) * sw / ow));
            double sr = 0, sg = 0, sb = 0;
            for (int y = ya; y < yb; ++y) {
                const float *r = img->r(y);
                const float *g = img->g(y);
                const float *b = img->b(y);
                for (int x = xa; x < xb; ++x) {
                    sr += r[x];
                    sg += g[x];
                    sb += b[x];
                }
            }
            const double n = double(yb - ya) * (xb - xa);
            ds.r(oy, ox) = static_cast<float>(sr / n);
            ds.g(oy, ox) = static_cast<float>(sg / n);
            ds.b(oy, ox) = static_cast<float>(sb / n);
        }
    }
    std::vector<float> vals[3];
    for (int c = 0; c < 3; ++c) {
        vals[c].resize(size_t(ow) * oh);
    }
    const double expGain =
        (params.exposure.enabled && std::isfinite(params.exposure.expcomp))
            ? std::pow(2.0, params.exposure.expcomp)
            : 1.0;
    const double expBlackOffset =
        (params.exposure.enabled && std::isfinite(params.exposure.black))
            ? (2000.0 * params.exposure.black)
            : 0.0;
    long long finitePixels = 0;
    long long anyAboveOne = 0;
    long long allAboveOne = 0;
    long long preToneAnyAboveOne = 0;
    long long preToneAllAboveOne = 0;
    for (int y = 0; y < oh; ++y) {
        const float *ch3[3] = {ds.r(y), ds.g(y), ds.b(y)};
        for (int x = 0; x < ow; ++x) {
            const double r = ch3[0][x];
            const double g = ch3[1][x];
            const double b = ch3[2][x];
            vals[0][size_t(y) * ow + x] = static_cast<float>(r);
            vals[1][size_t(y) * ow + x] = static_cast<float>(g);
            vals[2][size_t(y) * ow + x] = static_cast<float>(b);
            if (std::isfinite(r) && std::isfinite(g) && std::isfinite(b)) {
                ++finitePixels;
                const double mx = std::max(r, std::max(g, b));
                const double mn = std::min(r, std::min(g, b));
                if (mx > 65535.0) {
                    ++anyAboveOne;
                }
                if (mn > 65535.0) {
                    ++allAboveOne;
                }
                const double preToneMax =
                    std::max(mx * expGain - expBlackOffset, 0.0);
                const double preToneMin =
                    std::max(mn * expGain - expBlackOffset, 0.0);
                if (preToneMax > 65535.0) {
                    ++preToneAnyAboveOne;
                }
                if (preToneMin > 65535.0) {
                    ++preToneAllAboveOne;
                }
            }
        }
    }
    if (finitePixels > 0) {
        const double denom = double(finitePixels);
        res.anyAboveOneFrac = double(anyAboveOne) / denom;
        res.allAboveOneFrac = double(allAboveOne) / denom;
        res.preToneAnyAboveOneFrac = double(preToneAnyAboveOne) / denom;
        res.preToneAllAboveOneFrac = double(preToneAllAboveOne) / denom;
    }
    for (int c = 0; c < 3; ++c) {
        channelStats(vals[c], res.lo, res.hi, req.bins, res.ch[c]);
    }
    if (floorHitMask && floorHitMask->size() == size_t(iw) * ih) {
        long long floorHits[3] = {0, 0, 0};
        for (int y = ry0; y < ry1; ++y) {
            const uint8_t *mrow = floorHitMask->data() + size_t(y) * iw;
            for (int x = rx0; x < rx1; ++x) {
                const uint8_t bits = mrow[x];
                if (bits & 1u) {
                    ++floorHits[0];
                }
                if (bits & 2u) {
                    ++floorHits[1];
                }
                if (bits & 4u) {
                    ++floorHits[2];
                }
            }
        }
        const double totalSrc = double(sw) * sh;
        if (totalSrc > 0.0) {
            for (int c = 0; c < 3; ++c) {
                res.ch[c].floorHitFrac = double(floorHits[c]) / totalSrc;
            }
        }
    }
    if (!req.imagePath.empty()) {
        Image8 view(ow, oh);
        for (int y = 0; y < oh; ++y) {
            for (int x = 0; x < ow; ++x) {
                unsigned char *dst[3] = {&view.r(y, x), &view.g(y, x),
                                         &view.b(y, x)};
                for (int c = 0; c < 3; ++c) {
                    const double l = vals[c][size_t(y) * ow + x] / 65535.0;
                    double u = l <= 0.0031308
                                   ? 12.92 * l
                                   : 1.055 * std::pow(l, 1.0 / 2.4) - 0.055;
                    u = std::isfinite(u) ? std::max(0.0, std::min(1.0, u)) : 0.0;
                    *dst[c] = static_cast<unsigned char>(u * 255.0 + 0.5);
                }
            }
        }
        bool claimed = false;
        if (!req.overwritePreview) {
            if (!claimExclusivePreviewPath(req.imagePath, res.error)) {
                return false;
            }
            claimed = true;
        }
        if (view.saveAsJPEG(req.imagePath, 92) != IMIO_SUCCESS) {
            if (claimed) {
                g_unlink(req.imagePath.c_str());
            }
            res.error = "cannot write the stage image " + req.imagePath;
            return false;
        }
    }
    return true;
}

bool projectionStageStats(Imagefloat *img, const ProcParams &params,
                          const StageStatsRequest &req, StageStatsResult &res,
                          const PrintProjectionMetrics *metrics,
                          const std::vector<std::string> &suppressedTools)
{
    res = StageStatsResult();
    res.stage = req.stage;
    res.bins = req.bins;
    res.domain = (req.stage == SpotStage::PROJECTION_INPUT) ? "scene_edited"
                                                            : "display_linear";
    res.workingProfile = img ? img->colorSpace().raw()
                             : params.icm.workingProfile.raw();
    res.suppressedTools = suppressedTools;
    res.effectiveDrt = procparams::PrintProjectionParams::targetToString(
        params.printProjection.target);
    res.actualView.clear();

    if (req.stage != SpotStage::PROJECTION_INPUT &&
        req.stage != SpotStage::PROJECTED) {
        res.error = "stage_unavailable: expected projection_input or projected";
        return false;
    }
    if (!req.imagePath.empty()) {
        res.error = "stage_unavailable: preview JPEG is not supported for "
                    "projection_input or projected stages";
        return false;
    }
    if (req.bins < 2 || req.bins > 1024 || req.maxsize < 0) {
        res.error = "bins must be from 2 to 1024 and maxsize >= 0";
        return false;
    }
    if (req.hasRegion &&
        !(std::isfinite(req.x0) && std::isfinite(req.y0) &&
          std::isfinite(req.x1) && std::isfinite(req.y1) && req.x0 >= 0 &&
          req.y0 >= 0 && req.x1 <= 1 && req.y1 <= 1 && req.x0 < req.x1 &&
          req.y0 < req.y1)) {
        res.error = "the region must satisfy 0 <= x0 < x1 <= 1 and "
                    "0 <= y0 < y1 <= 1";
        return false;
    }

    res.lo = -6553.5;
    res.hi = 131070.0;

    // Make a RGB mode-safe view without mutating caller expectations
    img->setMode(Imagefloat::Mode::RGB, true);
    img->syncCpu();
    const int iw = img->getWidth();
    const int ih = img->getHeight();
    if (iw <= 0 || ih <= 0) {
        res.error = "stage_unavailable: empty image";
        return false;
    }
    res.sourceWidth = iw;
    res.sourceHeight = ih;

    res.region[0] = req.hasRegion ? req.x0 : 0.0;
    res.region[1] = req.hasRegion ? req.y0 : 0.0;
    res.region[2] = req.hasRegion ? req.x1 : 1.0;
    res.region[3] = req.hasRegion ? req.y1 : 1.0;

    int rx0 = 0, ry0 = 0, rx1 = iw, ry1 = ih;
    if (req.hasRegion) {
        rx0 = std::max(0, std::min(iw - 1, static_cast<int>(std::floor(req.x0 * iw))));
        ry0 = std::max(0, std::min(ih - 1, static_cast<int>(std::floor(req.y0 * ih))));
        rx1 = std::max(rx0 + 1, std::min(iw, static_cast<int>(std::ceil(req.x1 * iw))));
        ry1 = std::max(ry0 + 1, std::min(ih, static_cast<int>(std::ceil(req.y1 * ih))));
    }
    const int sw = rx1 - rx0;
    const int sh = ry1 - ry0;
    int ow = sw, oh = sh;
    const int longest = std::max(sw, sh);
    if (req.maxsize > 0 && longest > req.maxsize) {
        const double s = double(req.maxsize) / double(longest);
        ow = std::max(1, std::min(sw, static_cast<int>(std::floor(sw * s + 0.5))));
        oh = std::max(1, std::min(sh, static_cast<int>(std::floor(sh * s + 0.5))));
        res.sampled = true;
    } else {
        res.sampled = false;
    }
    res.width = ow;
    res.height = oh;

    // Box-average in linear light if downscaling, else copy region directly
    std::vector<float> vals[3];
    for (int c = 0; c < 3; ++c) {
        vals[c].resize(size_t(ow) * oh);
    }
    long long finitePixels = 0;
    long long anyAboveOne = 0;
    long long allAboveOne = 0;
    if (ow == sw && oh == sh) {
        for (int oy = 0; oy < oh; ++oy) {
            const float *rr = img->r(ry0 + oy);
            const float *rg = img->g(ry0 + oy);
            const float *rb = img->b(ry0 + oy);
            for (int ox = 0; ox < ow; ++ox) {
                const float r = rr[rx0 + ox];
                const float g = rg[rx0 + ox];
                const float b = rb[rx0 + ox];
                const size_t idx = size_t(oy) * ow + ox;
                vals[0][idx] = r;
                vals[1][idx] = g;
                vals[2][idx] = b;
                if (std::isfinite(r) && std::isfinite(g) && std::isfinite(b)) {
                    ++finitePixels;
                    const float mx = std::max(r, std::max(g, b));
                    const float mn = std::min(r, std::min(g, b));
                    if (mx > 65535.f) {
                        ++anyAboveOne;
                    }
                    if (mn > 65535.f) {
                        ++allAboveOne;
                    }
                }
            }
        }
    } else {
        Imagefloat ds(ow, oh);
        ds.syncCpuForWrite();
#ifdef _OPENMP
#pragma omp parallel for
#endif
        for (int oy = 0; oy < oh; ++oy) {
            const int ya = ry0 + static_cast<int>(int64_t(oy) * sh / oh);
            const int yb = std::max(
                ya + 1, ry0 + static_cast<int>(int64_t(oy + 1) * sh / oh));
            for (int ox = 0; ox < ow; ++ox) {
                const int xa = rx0 + static_cast<int>(int64_t(ox) * sw / ow);
                const int xb = std::max(
                    xa + 1, rx0 + static_cast<int>(int64_t(ox + 1) * sw / ow));
                double sr = 0, sg = 0, sb = 0;
                for (int y = ya; y < yb; ++y) {
                    const float *r = img->r(y);
                    const float *g = img->g(y);
                    const float *b = img->b(y);
                    for (int x = xa; x < xb; ++x) {
                        sr += r[x];
                        sg += g[x];
                        sb += b[x];
                    }
                }
                const double n = double(yb - ya) * (xb - xa);
                ds.r(oy, ox) = static_cast<float>(sr / n);
                ds.g(oy, ox) = static_cast<float>(sg / n);
                ds.b(oy, ox) = static_cast<float>(sb / n);
            }
        }
        for (int y = 0; y < oh; ++y) {
            const float *rr = ds.r(y);
            const float *rg = ds.g(y);
            const float *rb = ds.b(y);
            for (int x = 0; x < ow; ++x) {
                const float r = rr[x], g = rg[x], b = rb[x];
                const size_t idx = size_t(y) * ow + x;
                vals[0][idx] = r;
                vals[1][idx] = g;
                vals[2][idx] = b;
                if (std::isfinite(r) && std::isfinite(g) && std::isfinite(b)) {
                    ++finitePixels;
                    const float mx = std::max(r, std::max(g, b));
                    const float mn = std::min(r, std::min(g, b));
                    if (mx > 65535.f) {
                        ++anyAboveOne;
                    }
                    if (mn > 65535.f) {
                        ++allAboveOne;
                    }
                }
            }
        }
    }

    const double totalSampled = double(ow) * double(oh);
    if (totalSampled > 0.0) {
        res.anyAboveOneFrac = double(anyAboveOne) / totalSampled;
        res.allAboveOneFrac = double(allAboveOne) / totalSampled;
    }

    // Channel stats with sorted linear interpolation percentiles at (N-1)*p
    // and upper-endpoint inclusive histogram
    const double span = res.hi - res.lo;
    for (int c = 0; c < 3; ++c) {
        StageChannelStats &out = res.ch[c];
        out = StageChannelStats();
        out.hist.assign(req.bins, 0);
        std::vector<float> fin;
        fin.reserve(vals[c].size());
        double sum = 0.0;
        double mn = std::numeric_limits<double>::infinity();
        double mx = -std::numeric_limits<double>::infinity();
        long long negCount = 0;
        long long aboveOneCount = 0;
        for (float f : vals[c]) {
            if (!std::isfinite(f)) {
                ++out.nonfinite;
                continue;
            }
            const double d = f;
            fin.push_back(f);
            sum += d;
            mn = std::min(mn, d);
            mx = std::max(mx, d);
            if (d < 0.0) {
                ++negCount;
            }
            if (d > 65535.0) {
                ++aboveOneCount;
            }
            if (d < res.lo) {
                ++out.below;
            } else if (d > res.hi) {
                ++out.above;
            } else {
                int bin = static_cast<int>(((d - res.lo) / span) * req.bins);
                if (bin >= req.bins) {
                    bin = req.bins - 1;
                }
                if (bin < 0) {
                    bin = 0;
                }
                ++out.hist[bin];
            }
        }
        if (!fin.empty()) {
            out.min = mn;
            out.max = mx;
            out.mean = sum / double(fin.size());
            out.negativeFrac = double(negCount) / totalSampled;
            out.aboveOneFrac = double(aboveOneCount) / totalSampled;
            std::sort(fin.begin(), fin.end());
            auto pctInterp = [&fin](double p) -> double {
                const double pos = p * double(fin.size() - 1);
                const size_t i0 = static_cast<size_t>(std::floor(pos));
                const size_t i1 = std::min(fin.size() - 1, i0 + 1);
                const double frac = pos - double(i0);
                return double(fin[i0]) * (1.0 - frac) + double(fin[i1]) * frac;
            };
            out.p01 = pctInterp(0.01);
            out.p50 = pctInterp(0.50);
            out.p99 = pctInterp(0.99);
        }
    }

    res.projTotalPixels = uint64_t(sw) * uint64_t(sh);
    if (metrics) {
        if (!metrics->effectiveDrt.empty()) {
            res.effectiveDrt = metrics->effectiveDrt;
        }
        res.stockSha256 = metrics->stockSha256;
        res.standardsSha256 = metrics->standardsSha256;
        res.modelType = metrics->modelType;
        res.quality = metrics->quality;
        res.actualView = metrics->actualView;
        if (metrics->totalPixels > 0) {
            res.hasProjectionMetrics = true;
            res.projIsAgx = metrics->isAgx;
            res.projTotalPixels = metrics->totalPixels;
            res.negVirtualCount = metrics->negativeVirtualPixels;
            const double denom = double(metrics->totalPixels);
            res.negVirtualFrac = double(metrics->negativeVirtualPixels) / denom;
            for (int c = 0; c < 3; ++c) {
                res.hdLowHits[c] = metrics->hdLowHits[c];
                res.hdHighHits[c] = metrics->hdHighHits[c];
                res.agxLowRailHits[c] = metrics->agxLowRailHits[c];
                res.agxHighRailHits[c] = metrics->agxHighRailHits[c];
                res.hdLowHitFrac[c] = double(metrics->hdLowHits[c]) / denom;
                res.hdHighHitFrac[c] = double(metrics->hdHighHits[c]) / denom;
                res.agxLowRailHitFrac[c] =
                    double(metrics->agxLowRailHits[c]) / denom;
                res.agxHighRailHitFrac[c] =
                    double(metrics->agxHighRailHits[c]) / denom;
            }
        }
    }
    return true;
}

std::string stageStatsJson(const StageStatsResult &res)
{
    std::ostringstream o;
    o.imbue(std::locale::classic());
    o.precision(9);
    if (res.stage == SpotStage::PROJECTION_INPUT ||
        res.stage == SpotStage::PROJECTED) {
        o << "{\"stage\":\"" << stageName(res.stage) << "\",\"unit\":\""
          << stageUnit(res.stage) << "\",\"domain\":";
        jstr(o, res.domain);
        o << ",\"working_profile\":";
        jstr(o, res.workingProfile);
        o << ",\"width\":" << res.width << ",\"height\":" << res.height
          << ",\"source_width\":" << res.sourceWidth
          << ",\"source_height\":" << res.sourceHeight << ",\"region\":[";
        for (int i = 0; i < 4; ++i) {
            if (i) {
                o << ",";
            }
            jnum(o, res.region[i]);
        }
        o << "],\"sampled\":" << (res.sampled ? "true" : "false")
          << ",\"bins\":" << (res.bins > 0 ? res.bins : int(res.ch[0].hist.size()))
          << ",\"range\":[";
        jnum(o, res.lo);
        o << ",";
        jnum(o, res.hi);
        o << "],\"any_above_one_frac\":";
        jnum(o, res.anyAboveOneFrac);
        o << ",\"all_above_one_frac\":";
        jnum(o, res.allAboveOneFrac);
        o << ",\"channels\":[";
        for (int c = 0; c < 3; ++c) {
            const StageChannelStats &s = res.ch[c];
            o << (c ? "," : "") << "{";
            const char *names[] = {"min",          "max",           "mean",
                                   "p01",          "p50",           "p99",
                                   "negative_frac", "above_one_frac"};
            const double nums[] = {s.min,          s.max,          s.mean,
                                   s.p01,          s.p50,          s.p99,
                                   s.negativeFrac, s.aboveOneFrac};
            for (int i = 0; i < 8; ++i) {
                o << "\"" << names[i] << "\":";
                jnum(o, nums[i]);
                o << ",";
            }
            o << "\"underflow_count\":" << s.below
              << ",\"overflow_count\":" << s.above
              << ",\"nonfinite\":" << s.nonfinite << ",\"hist\":[";
            for (size_t i = 0; i < s.hist.size(); ++i) {
                o << (i ? "," : "") << s.hist[i];
            }
            o << "]}";
        }
        o << "],\"projection_metrics\":{";
        o << "\"effective_drt\":";
        jstr(o, res.effectiveDrt);
        o << ",\"suppressed_tools\":[";
        for (size_t i = 0; i < res.suppressedTools.size(); ++i) {
            if (i) {
                o << ",";
            }
            jstr(o, res.suppressedTools[i]);
        }
        o << "],\"stock_sha256\":";
        jstr(o, res.stockSha256);
        o << ",\"standards_sha256\":";
        jstr(o, res.standardsSha256);
        o << ",\"model\":";
        jstr(o, res.modelType);
        o << ",\"quality\":";
        jstr(o, res.quality);
        o << ",\"actual_view\":";
        jstr(o, res.actualView);
        if (res.projTotalPixels > 0) {
            o << ",\"pixel_count\":" << res.projTotalPixels;
        }
        if (res.hasProjectionMetrics) {
            if (res.projIsAgx) {
                o << ",\"agx_low_rail_hits\":[" << res.agxLowRailHits[0] << ","
                  << res.agxLowRailHits[1] << "," << res.agxLowRailHits[2]
                  << "],\"agx_high_rail_hits\":[" << res.agxHighRailHits[0]
                  << "," << res.agxHighRailHits[1] << ","
                  << res.agxHighRailHits[2]
                  << "],\"agx_rail_hit_frac\":{\"low\":[";
                for (int c = 0; c < 3; ++c) {
                    if (c) {
                        o << ",";
                    }
                    jnum(o, res.agxLowRailHitFrac[c]);
                }
                o << "],\"high\":[";
                for (int c = 0; c < 3; ++c) {
                    if (c) {
                        o << ",";
                    }
                    jnum(o, res.agxHighRailHitFrac[c]);
                }
                o << "]}";
            } else {
                o << ",\"negative_virtual_count\":" << res.negVirtualCount
                  << ",\"negative_virtual_frac\":";
                jnum(o, res.negVirtualFrac);
                o << ",\"hd_low_hits\":[" << res.hdLowHits[0] << ","
                  << res.hdLowHits[1] << "," << res.hdLowHits[2]
                  << "],\"hd_high_hits\":[" << res.hdHighHits[0] << ","
                  << res.hdHighHits[1] << "," << res.hdHighHits[2]
                  << "],\"hd_low_hit_frac\":[";
                for (int c = 0; c < 3; ++c) {
                    if (c) {
                        o << ",";
                    }
                    jnum(o, res.hdLowHitFrac[c]);
                }
                o << "],\"hd_high_hit_frac\":[";
                for (int c = 0; c < 3; ++c) {
                    if (c) {
                        o << ",";
                    }
                    jnum(o, res.hdHighHitFrac[c]);
                }
                o << "]";
            }
        }
        o << "}}";
        return o.str();
    }

    o << "{\"stage\":\"" << stageName(res.stage) << "\",\"unit\":\""
      << stageUnit(res.stage) << "\",\"film\":\"" << res.film
      << "\",\"width\":" << res.width << ",\"height\":" << res.height
      << ",\"source_width\":" << res.sourceWidth
      << ",\"source_height\":" << res.sourceHeight
      << ",\"bins\":" << (res.bins > 0 ? res.bins : int(res.ch[0].hist.size()))
      << ",\"w\":";
    jnum(o, res.w);
    o << ",\"range\":[";
    jnum(o, res.lo);
    o << ",";
    jnum(o, res.hi);
    o << "],\"any_above_one_frac\":";
    jnum(o, res.anyAboveOneFrac);
    o << ",\"all_above_one_frac\":";
    jnum(o, res.allAboveOneFrac);
    o << ",\"pre_tone_any_above_one_frac\":";
    jnum(o, res.preToneAnyAboveOneFrac);
    o << ",\"pre_tone_all_above_one_frac\":";
    jnum(o, res.preToneAllAboveOneFrac);
    o << ",\"channels\":[";
    for (int c = 0; c < 3; ++c) {
        const StageChannelStats &s = res.ch[c];
        o << (c ? "," : "") << "{";
        const char *names[] = {"min",          "max",           "mean",
                               "p01",          "p50",           "p99",
                               "negative_frac", "above_one_frac",
                               "floor_hit_frac"};
        const double nums[] = {s.min,          s.max,          s.mean,
                               s.p01,          s.p50,          s.p99,
                               s.negativeFrac, s.aboveOneFrac, s.floorHitFrac};
        for (int i = 0; i < 9; ++i) {
            o << "\"" << names[i] << "\":";
            jnum(o, nums[i]);
            o << ",";
        }
        o << "\"below\":" << s.below << ",\"above\":" << s.above
          << ",\"nonfinite\":" << s.nonfinite << ",\"hist\":[";
        for (size_t i = 0; i < s.hist.size(); ++i) {
            o << (i ? "," : "") << s.hist[i];
        }
        o << "]}";
    }
    o << "]}";
    return o.str();
}

} } // namespace art::engine
