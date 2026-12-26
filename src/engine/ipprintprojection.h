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
#pragma once

#include "linalgebra.h"
#include "procparams.h"
#include <array>
#include <cstdint>
#include <glibmm/ustring.h>
#include <lcms2.h>
#include <memory>
#include <string>
#include <vector>

namespace art { namespace engine {

class IImage8;
class Imagefloat;

struct PrintStockAccessPolicy {
    bool enforced = false;
    std::vector<Glib::ustring> roots;
    std::vector<Glib::ustring> exactFiles;
};

class ScopedPrintStockAccessPolicy {
public:
    explicit ScopedPrintStockAccessPolicy(
        const PrintStockAccessPolicy &policy);
    ~ScopedPrintStockAccessPolicy();
    ScopedPrintStockAccessPolicy(const ScopedPrintStockAccessPolicy &) = delete;
    ScopedPrintStockAccessPolicy &
    operator=(const ScopedPrintStockAccessPolicy &) = delete;

    static const PrintStockAccessPolicy *current();

private:
    PrintStockAccessPolicy policy_;
    const PrintStockAccessPolicy *prev_ = nullptr;
};

struct RenderedThumbnailIdentity {
    std::string monitorHash;
    std::string extraIdentityKey;
    bool valid = false;
};

void recordRenderedThumbnailIdentity(const IImage8 *img,
                                     const RenderedThumbnailIdentity &id);
bool takeRenderedThumbnailIdentity(const IImage8 *img,
                                   RenderedThumbnailIdentity &out);

struct PrintProjectionError {
    std::string code;    // e.g. invalid_projection, stock_missing, stock_changed,
                         // stock_invalid, unsupported_view, nonfinite_pixel
    std::string message;

    bool ok() const { return code.empty(); }
    void clear()
    {
        code.clear();
        message.clear();
    }
    void set(const std::string &c, const std::string &m)
    {
        code = c;
        message = m;
    }
    std::string full() const
    {
        if (code.empty()) {
            return {};
        }
        return message.empty() ? code : (code + ": " + message);
    }
};

struct PrintStockProvenance {
    std::string author;
    std::string source;
    std::string revision;
    std::string license;
    std::string process;
    std::string geometry;
    std::string method; // "measured" | "derived" | "creative"
    std::string notes;
};

struct PrintStockPchip {
    std::vector<double> h;
    std::vector<double> D;
    std::vector<double> d; // h[i+1] - h[i]
    std::vector<double> m; // slopes, m[0] = m[N-1] = 0 for C1 flat tails
    double dMin = 0.0;
    double dMax = 1.0;
    double deltaD = 1.0;

    bool build(const std::vector<double> &hKnots,
               const std::vector<double> &dKnots, std::string &err);
    double evalD(double hVal, bool &lowHit, bool &highHit) const;
    double evalNorm(double hVal, bool &lowHit, bool &highHit) const;
};

struct PrintStock {
    enum class Medium { Film, Paper };
    enum class ModelType { Primaries, Transmission, Reflection, KM };

    std::string id;
    std::string name;
    Medium medium = Medium::Paper;
    PrintStockProvenance provenance;

    // Coupling
    double sceneMatrix[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    double beta[3] = {0.6, 0.6, 0.6};
    double layerMix[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    double grayLogH[3] = {0, 0, 0};
    double flashRatio[3] = {1, 1, 1};
    bool layerMixIsIdentity = true;

    // Forward sensitometry (R-sensitive/C, G-sensitive/M, B-sensitive/Y)
    PrintStockPchip curves[3];

    // Optical model
    ModelType modelType = ModelType::Primaries;
    int gridSize = 65;

    // Primaries model
    double primariesXY[3][2] = {{0.64, 0.33}, {0.30, 0.60}, {0.15, 0.06}};
    double whiteXY[2] = {0.3127, 0.3290};
    double primariesToXYZ_D50[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};

    // Spectral arrays (401 samples: 380..780 nm at 1 nm)
    static constexpr int SPECTRAL_N = 401;
    std::vector<double> baseSpec;    // baseD (transmission) or baseR (reflection)
    std::vector<double> deltaD[3];   // CMY incremental density spectra

    // Kubelka-Munk + Saunderson
    std::vector<double> kmK0;
    std::vector<double> kmS0;
    std::vector<double> kmK[3];
    std::vector<double> kmS[3];
    double kmK1 = 0.0;
    double kmK2 = 0.0;
    bool kmSpecularIncluded = false;

    // Viewing
    std::string defaultView;
    std::vector<std::string> allowedViews;
    std::vector<double> embeddedSpd; // 401 pts if "embedded" in allowedViews
    std::string embeddedSpdSha256;

    // Identity
    std::string sha256;
    std::string sourcePath;

    const char *modelTypeString() const;
    const char *mediumString() const;
};

struct PrintStockCatalogEntry {
    std::string id;
    std::string name;
    std::string medium;
    std::string file;
    std::string sha256;
    std::string modelType;
    std::string defaultView;
    std::vector<std::string> allowedViews;
    std::string method;
    std::string license;
    std::string attribution;
    bool approximation = false;
    bool available = false;
    std::string unavailableReason;
};

struct SpectralStandards {
    static constexpr int N = 401;
    std::array<double, N> cieX{};
    std::array<double, N> cieY{};
    std::array<double, N> cieZ{};
    std::array<double, N> d50{};
    std::array<double, N> d65{};
    std::array<double, N> xenon{};
    std::string fileSha256;
    std::string observerSha256;
    std::string d50Sha256;
    std::string d65Sha256;
    std::string xenonSha256;
};

struct PrintLUT3D {
    int gridSize = 65;
    std::vector<float> data; // N*N*N*3 float32 D50 PCS XYZ

    size_t bytes() const { return data.size() * sizeof(float); }
    void evalTetra(double n0, double n1, double n2, double outXYZ[3]) const;
};

struct PrintProjectionRegion {
    int x0 = 0;
    int y0 = 0;
    int x1 = 0;
    int y1 = 0;
    bool active() const { return x1 > x0 && y1 > y0; }
};

struct PrintProjectionMetrics {
    bool isAgx = false;
    uint64_t totalPixels = 0;
    uint64_t negativeVirtualPixels = 0;
    std::array<uint64_t, 3> hdLowHits{{0, 0, 0}};
    std::array<uint64_t, 3> hdHighHits{{0, 0, 0}};
    std::array<uint64_t, 3> agxLowRailHits{{0, 0, 0}};
    std::array<uint64_t, 3> agxHighRailHits{{0, 0, 0}};
    std::string effectiveDrt;
    std::string stockSha256;
    std::string standardsSha256;
    std::string modelType;
    std::string quality;
    std::string actualView;
    bool gamutCompressorActive = false;
    bool gamutCompressed = false;
    double gamutAffectedFrac = 0.0;
    std::string gamutPath;
};

/**
 * Single-DRT effective-params resolver.
 * Never mutates `requested`. When `requested.printProjection.enabled`,
 * suppresses toneCurve (and histmatching), logenc (and autocompute), and
 * filmSimulation (both slots) in `effective`, optionally recording the names
 * of suppressed active tools in `suppressedOut`.
 */
void resolveEffectiveProcParams(
    const procparams::ProcParams &requested,
    procparams::ProcParams &effective,
    std::vector<std::string> *suppressedOut = nullptr);

/**
 * Directory containing built-in print stocks (`manifest.json`,
 * `spectral_standards.json`, and built-in stock JSON files).
 */
Glib::ustring getPrintStocksDir();

/**
 * Enforce local regular-file access boundary BEFORE opening or reading any
 * custom print stock or manifest asset. Rejects UNC/network/device paths,
 * non-regular files, and paths outside `accessPolicy` (`roots` containment OR
 * exact match in `exactFiles`) when `accessPolicy.enforced` is true.
 */
bool checkPrintStockAccessPath(
    const Glib::ustring &path,
    const PrintStockAccessPolicy &accessPolicy,
    Glib::ustring &canonicalOut,
    PrintProjectionError &err);

/**
 * Enumerate built-in print stocks (including analytic `agx_neutral_v1` and
 * spectral stocks from `<dataDir>/print_stocks/manifest.json`).
 */
std::vector<PrintStockCatalogEntry>
listBuiltInPrintStocks(PrintProjectionError *err = nullptr);

/**
 * Strictly parse and validate a `art.print-stock` v1 JSON file via a single
 * opened file handle, verifying local regular disk file identity and
 * `accessPolicy` before reading, and computing its exact-bytes lowercase
 * SHA-256 from that same read buffer.
 */
bool validatePrintStockFile(
    const Glib::ustring &path, PrintStock &outStock, PrintProjectionError &err,
    const PrintStockAccessPolicy *accessPolicy = nullptr);

/**
 * Strictly parse and validate a `art.print-stock` v1 JSON from raw bytes.
 */
bool validatePrintStockBytes(const std::string &rawBytes,
                             const std::string &sourceLabel,
                             PrintStock &outStock, PrintProjectionError &err);

/**
 * Allowed view modes for a given Target enum (enforcing Section 7 contract).
 */
std::vector<procparams::PrintProjectionParams::View>
getAllowedViewsForTarget(procparams::PrintProjectionParams::Target target);

bool isViewCompatibleWithTarget(
    procparams::PrintProjectionParams::Target target,
    procparams::PrintProjectionParams::View view);

/**
 * Resolve effective Print Projection metadata (DRT, resolved view — never
 * literal "stock", stock SHA-256, standards SHA-256, model type, quality)
 * without running the pixel pipeline.
 */
bool resolvePrintProjectionInfo(
    const procparams::PrintProjectionParams &pp,
    PrintProjectionMetrics &outInfo, PrintProjectionError &err,
    const PrintStockAccessPolicy *accessPolicy = nullptr);

/**
 * Compute an asset identity cache key incorporating target, resolved view,
 * stock SHA-256 (or "analytic"/error sentinel), and spectral standards SHA-256
 * for StageCache and ThumbImageCache invalidation.
 */
std::string computePrintProjectionAssetKey(
    const procparams::PrintProjectionParams &pp,
    const PrintStockAccessPolicy *accessPolicy = nullptr);

/**
 * Load a built-in stock by Target enum (verifying manifest SHA-256).
 */
bool loadBuiltInPrintStock(procparams::PrintProjectionParams::Target target,
                           PrintStock &outStock, PrintProjectionError &err);

/**
 * Load and cache the 401-point CIE 1931 2-deg observer and D50/D65/Xenon SPDs.
 */
bool loadSpectralStandards(SpectralStandards &out, PrintProjectionError &err);

/**
 * Direct binary64 401-pt spectral integration for one normalized density triple
 * n = (n0, n1, n2) in [0, 1]^3, returning Bradford-adapted D50 PCS XYZ U(n).
 */
bool evaluateSpectralDirect(const PrintStock &stock,
                            const SpectralStandards &stdSpec,
                            const std::string &resolvedView, double n0,
                            double n1, double n2, double outXYZ_D50[3],
                            PrintProjectionError &err);

/**
 * Thread-safe 64 MiB LRU cache of 65^3 or 129^3 tetrahedral D50 XYZ LUTs.
 */
std::shared_ptr<const PrintLUT3D>
getOrBakePrintLUT(const PrintStock &stock, const SpectralStandards &stdSpec,
                  const std::string &resolvedView, PrintProjectionError &err);

void clearPrintLUTCache();
size_t getPrintLUTCacheBakeCount();

/**
 * Exact Section 4.1 AgX Neutral ART v1 evaluation in Rec2020 linear light.
 */
void evalAgxNeutralV1(const double inRec2020[3], double outRec2020[3],
                      bool railLow[3] = nullptr, bool railHigh[3] = nullptr);

/**
 * Apply Stage 3 Print Projection to `img` in-place (RGB working space, 0..65535
 * nominal, unbounded positive/negative input preserved where valid).
 * Fails cleanly via `err` on invalid/missing stock, bad view, or nonfinite pixels.
 * When `metrics != nullptr` and `metricsRegion != nullptr && metricsRegion->active()`,
 * all `metrics` pixel counters are accumulated strictly over `[x0, x1) x [y0, y1)`.
 */
bool applyPrintProjection(
    Imagefloat *img, const procparams::PrintProjectionParams &pp,
    bool multiThread, PrintProjectionError &err,
    PrintProjectionMetrics *metrics = nullptr,
    const PrintProjectionRegion *metricsRegion = nullptr,
    const PrintStockAccessPolicy *accessPolicy = nullptr);

/**
 * Section 4.2 Destination Gamut Compression (C1 radial knee a = 0.90)
 * preserving destination luminance Y = w . c and opponent direction.
 */
class DestGamutCompressor {
public:
    DestGamutCompressor() = default;

    bool init(cmsHPROFILE oprof, const procparams::ColorManagementParams &icm,
              const Glib::ustring &workingSpace);
    bool initMatrix(const double mDest[3][3], const double wSrc[3][3]);

    bool valid() const { return valid_; }
    const Mat33<float> &workToDestMatrix() const { return workToDest_; }

    bool mapLinearDest(float &r, float &g, float &b) const;
    bool mapWorkingToDest(const float inWork[3], float outDest[3]) const;

private:
    bool valid_ = false;
    Mat33<float> workToDest_{};
    double w_[3] = {0.2126, 0.7152, 0.0722};
};

}} // namespace art::engine
