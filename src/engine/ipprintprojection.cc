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

#include "ipprintprojection.h"
#include "../gui/options.h"
#include "../utils/config.h"
#include "../utils/multilangmgr.h"
#include "../utils/pathutils.h"
#include "cJSON.h"
#include "iccstore.h"
#include "imagefloat.h"
#include "improcfun.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <glib.h>
#include <glib/gstdio.h>
#include <glibmm.h>
#include <list>
#include <mutex>
#include <set>
#include <sstream>
#include <unordered_map>
#include <unordered_set>

#if defined(WIN32) || defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef NOGDI
#define NOGDI
#endif
#include <windows.h>
#else
#include <cerrno>
#include <climits>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

#ifdef _OPENMP
#include <omp.h>
#endif

namespace art { namespace engine {

namespace {

// Standard ICC D50 PCS white point (Y = 1)
constexpr double PCS_D50[3] = {0.96422, 1.0, 0.82521};

// Bradford cone-response matrix H (Section 3.1)
constexpr double BRADFORD_H[3][3] = {
    { 0.8951,  0.2664, -0.1614},
    {-0.7502,  1.7135,  0.0367},
    { 0.0389, -0.0685,  1.0296}
};

inline void mat3Mul(const double A[3][3], const double B[3][3], double C[3][3])
{
    double tmp[3][3];
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            tmp[i][j] = A[i][0] * B[0][j] + A[i][1] * B[1][j] +
                        A[i][2] * B[2][j];
        }
    }
    std::memcpy(C, tmp, sizeof(tmp));
}

inline void mat3Vec(const double M[3][3], const double v[3], double out[3])
{
    const double x = M[0][0] * v[0] + M[0][1] * v[1] + M[0][2] * v[2];
    const double y = M[1][0] * v[0] + M[1][1] * v[1] + M[1][2] * v[2];
    const double z = M[2][0] * v[0] + M[2][1] * v[1] + M[2][2] * v[2];
    out[0] = x;
    out[1] = y;
    out[2] = z;
}

bool mat3Inv(const double M[3][3], double inv[3][3])
{
    const double c00 = M[1][1] * M[2][2] - M[1][2] * M[2][1];
    const double c01 = -(M[1][0] * M[2][2] - M[1][2] * M[2][0]);
    const double c02 = M[1][0] * M[2][1] - M[1][1] * M[2][0];
    const double det = M[0][0] * c00 + M[0][1] * c01 + M[0][2] * c02;
    if (!std::isfinite(det) || std::fabs(det) < 1e-18) {
        return false;
    }
    const double invDet = 1.0 / det;
    double tmp[3][3];
    tmp[0][0] = c00 * invDet;
    tmp[1][0] = c01 * invDet;
    tmp[2][0] = c02 * invDet;

    tmp[0][1] = -(M[0][1] * M[2][2] - M[0][2] * M[2][1]) * invDet;
    tmp[1][1] = (M[0][0] * M[2][2] - M[0][2] * M[2][0]) * invDet;
    tmp[2][1] = -(M[0][0] * M[2][1] - M[0][1] * M[2][0]) * invDet;

    tmp[0][2] = (M[0][1] * M[1][2] - M[0][2] * M[1][1]) * invDet;
    tmp[1][2] = -(M[0][0] * M[1][2] - M[0][2] * M[1][0]) * invDet;
    tmp[2][2] = (M[0][0] * M[1][1] - M[0][1] * M[1][0]) * invDet;

    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            if (!std::isfinite(tmp[i][j])) {
                return false;
            }
        }
    }
    std::memcpy(inv, tmp, sizeof(tmp));
    return true;
}

// Compute exact 2-norm condition number of 3x3 matrix via Jacobi eigenvalues of M^T M
double mat3Cond2(const double M[3][3])
{
    double A[3][3];
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            A[i][j] = M[0][i] * M[0][j] + M[1][i] * M[1][j] + M[2][i] * M[2][j];
        }
    }
    for (int iter = 0; iter < 50; ++iter) {
        int p = 0, q = 1;
        double maxOff = std::fabs(A[0][1]);
        if (std::fabs(A[0][2]) > maxOff) {
            maxOff = std::fabs(A[0][2]);
            p = 0;
            q = 2;
        }
        if (std::fabs(A[1][2]) > maxOff) {
            maxOff = std::fabs(A[1][2]);
            p = 1;
            q = 2;
        }
        if (maxOff < 1e-15) {
            break;
        }
        const double diff = A[q][q] - A[p][p];
        const double phi = 0.5 * std::atan2(2.0 * A[p][q], diff);
        const double c = std::cos(phi);
        const double s = std::sin(phi);
        const double app = A[p][p], aqq = A[q][q], apq = A[p][q];
        A[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq;
        A[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq;
        A[p][q] = A[q][p] = 0.0;
        const int r = 3 - p - q;
        const double arp = A[r][p], arq = A[r][q];
        A[r][p] = A[p][r] = c * arp - s * arq;
        A[r][q] = A[q][r] = s * arp + c * arq;
    }
    const double lmin = std::min({A[0][0], A[1][1], A[2][2]});
    const double lmax = std::max({A[0][0], A[1][1], A[2][2]});
    if (!(lmin > 0.0) || !(lmax > 0.0) || !std::isfinite(lmin) ||
        !std::isfinite(lmax)) {
        return 1e30;
    }
    return std::sqrt(lmax / lmin);
}

bool computeBradfordCAT(const double srcW[3], const double dstW[3],
                        double T[3][3])
{
    double Hinv[3][3];
    if (!mat3Inv(BRADFORD_H, Hinv)) {
        return false;
    }
    double cSrc[3], cDst[3];
    mat3Vec(BRADFORD_H, srcW, cSrc);
    mat3Vec(BRADFORD_H, dstW, cDst);
    for (int i = 0; i < 3; ++i) {
        if (!std::isfinite(cSrc[i]) || !std::isfinite(cDst[i]) ||
            cSrc[i] <= 1e-12 || cDst[i] <= 1e-12) {
            return false;
        }
    }
    double diagH[3][3];
    for (int i = 0; i < 3; ++i) {
        const double gain = cDst[i] / cSrc[i];
        for (int j = 0; j < 3; ++j) {
            diagH[i][j] = gain * BRADFORD_H[i][j];
        }
    }
    mat3Mul(Hinv, diagH, T);
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            if (!std::isfinite(T[i][j])) {
                return false;
            }
        }
    }
    return true;
}

void workingMatrixDouble(const Glib::ustring &space, double W[3][3])
{
    TMatrix m = ICCStore::getInstance()->workingSpaceMatrix(space);
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            W[i][j] = static_cast<double>(m[i][j]);
        }
    }
}

// Normalize outer working-space RGB -> D50 PCS XYZ matrix by its actual white
// row sum so W * [1,1,1]^T == PCS_D50 and W^-1 * PCS_D50 == [1,1,1]^T in both
// directions across sRGB, Rec2020, ACEScg, ProPhoto, etc.
bool workingMatrixNormalizedD50(const Glib::ustring &space, double W[3][3],
                                double Winv[3][3], PrintProjectionError &err)
{
    workingMatrixDouble(space, W);
    for (int r = 0; r < 3; ++r) {
        double rowSum = 0.0;
        for (int c = 0; c < 3; ++c) {
            if (!std::isfinite(W[r][c])) {
                err.set("invalid_projection",
                        "non-finite working space matrix for " + space.raw());
                return false;
            }
            rowSum += W[r][c];
        }
        if (!std::isfinite(rowSum) || rowSum <= 1e-12) {
            err.set("invalid_projection",
                    "degenerate working space matrix white for " + space.raw());
            return false;
        }
        const double scale = PCS_D50[r] / rowSum;
        for (int c = 0; c < 3; ++c) {
            W[r][c] *= scale;
            if (!std::isfinite(W[r][c])) {
                err.set("invalid_projection",
                        "non-finite normalized working matrix for " +
                            space.raw());
                return false;
            }
        }
    }
    if (!mat3Inv(W, Winv)) {
        err.set("invalid_projection",
                "singular working space matrix for " + space.raw());
        return false;
    }
    return true;
}

std::string sha256Hex(const void *data, size_t len)
{
    gchar *hex = g_compute_checksum_for_data(
        G_CHECKSUM_SHA256, static_cast<const guchar *>(data), len);
    std::string res = hex ? hex : "";
    g_free(hex);
    return res;
}

std::string sha256Doubles(const double *arr, size_t count)
{
    return sha256Hex(arr, count * sizeof(double));
}

bool isValidSha256Hex(const std::string &s)
{
    if (s.size() != 64) {
        return false;
    }
    for (unsigned char ch : s) {
        if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))) {
            return false;
        }
    }
    return true;
}

bool hasUriSchemePrefix(const std::string &raw)
{
    const size_t pos = raw.find("://");
    if (pos == std::string::npos || pos < 2) {
        return false;
    }
    if (!std::isalpha(static_cast<unsigned char>(raw[0]))) {
        return false;
    }
    for (size_t i = 1; i < pos; ++i) {
        const unsigned char c = static_cast<unsigned char>(raw[i]);
        if (!(std::isalnum(c) || c == '+' || c == '-' || c == '.')) {
            return false;
        }
    }
    return true;
}

#if defined(WIN32) || defined(_WIN32)
bool isWindowsReservedDeviceSegment(const std::string &seg)
{
    std::string s = seg;
    while (!s.empty() && (s.back() == ' ' || s.back() == '.')) {
        s.pop_back();
    }
    const size_t dot = s.find('.');
    if (dot != std::string::npos) {
        s.resize(dot);
    }
    if (s.empty() || s.size() > 4) {
        return false;
    }
    std::string up;
    up.reserve(s.size());
    for (unsigned char c : s) {
        up.push_back(static_cast<char>(std::toupper(c)));
    }
    if (up == "CON" || up == "PRN" || up == "AUX" || up == "NUL") {
        return true;
    }
    if (up.size() == 4 && (up.compare(0, 3, "COM") == 0 ||
                           up.compare(0, 3, "LPT") == 0)) {
        if (up[3] >= '1' && up[3] <= '9') {
            return true;
        }
    }
    return false;
}

bool utf8ToWide(const std::string &u8, std::wstring &out)
{
    if (u8.empty()) {
        out.clear();
        return true;
    }
    const int needed = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, u8.data(), static_cast<int>(u8.size()),
        nullptr, 0);
    if (needed <= 0) {
        return false;
    }
    out.resize(static_cast<size_t>(needed));
    return MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, u8.data(),
                               static_cast<int>(u8.size()), &out[0],
                               needed) == needed;
}

bool wideToUtf8(const std::wstring &w, std::string &out)
{
    if (w.empty()) {
        out.clear();
        return true;
    }
    const int needed = WideCharToMultiByte(
        CP_UTF8, 0, w.data(), static_cast<int>(w.size()), nullptr, 0, nullptr,
        nullptr);
    if (needed <= 0) {
        return false;
    }
    out.resize(static_cast<size_t>(needed));
    return WideCharToMultiByte(CP_UTF8, 0, w.data(),
                               static_cast<int>(w.size()), &out[0], needed,
                               nullptr, nullptr) == needed;
}

bool normalizeWinFinalPath(const std::wstring &finalW, std::string &outUtf8)
{
    // Reject UNC final paths (e.g. local symlink pointing to \\?\UNC\server\share)
    if (finalW.size() >= 8 && finalW.compare(0, 4, L"\\\\?\\") == 0) {
        const wchar_t u = finalW[4];
        const wchar_t n = finalW[5];
        const wchar_t c = finalW[6];
        const wchar_t s = finalW[7];
        if ((u == L'U' || u == L'u') && (n == L'N' || n == L'n') &&
            (c == L'C' || c == L'c') && (s == L'\\' || s == L'/')) {
            return false;
        }
        // Only allow standard local drive letter paths \\?\X:\...
        if (finalW.size() >= 7 &&
            ((finalW[4] >= L'A' && finalW[4] <= L'Z') ||
             (finalW[4] >= L'a' && finalW[4] <= L'z')) &&
            finalW[5] == L':' && finalW[6] == L'\\') {
            return wideToUtf8(finalW.substr(4), outUtf8);
        }
        return false;
    }
    if (finalW.size() >= 2 &&
        (finalW[0] == L'\\' || finalW[0] == L'/') &&
        (finalW[1] == L'\\' || finalW[1] == L'/')) {
        return false;
    }
    return wideToUtf8(finalW, outUtf8);
}
#endif

// Pure syntactic rejection BEFORE any stat/open/Win32 FS call
bool isDisallowedNetworkOrDevicePath(const std::string &raw,
                                     std::string &reason)
{
    if (raw.empty()) {
        reason = "empty path";
        return true;
    }
    if (raw.find('\0') != std::string::npos) {
        reason = "path contains NUL byte";
        return true;
    }
    if (hasUriSchemePrefix(raw)) {
        reason = "network or URI path is not permitted";
        return true;
    }
    if (raw.size() >= 2 &&
        (raw[0] == '\\' || raw[0] == '/') &&
        (raw[1] == '\\' || raw[1] == '/')) {
        reason = "UNC, network, or device namespace path is not permitted";
        return true;
    }
#if defined(WIN32) || defined(_WIN32)
    for (size_t i = 0; i < raw.size(); ++i) {
        if (raw[i] == ':') {
            const bool isDriveColon =
                (i == 1 &&
                 std::isalpha(static_cast<unsigned char>(raw[0])));
            if (!isDriveColon) {
                reason = "alternate data stream or device colon not permitted";
                return true;
            }
        }
    }
    size_t start = 0;
    while (start < raw.size()) {
        size_t end = raw.find_first_of("\\/", start);
        if (end == std::string::npos) {
            end = raw.size();
        }
        if (end > start) {
            const std::string seg = raw.substr(start, end - start);
            if (isWindowsReservedDeviceSegment(seg)) {
                reason = "Windows reserved device name not permitted";
                return true;
            }
        }
        start = end + 1;
    }
#endif
    return false;
}

bool isManifestRelativeFilename(const std::string &rel, std::string &reason)
{
    if (rel.empty() || rel.size() > 256) {
        reason = "manifest member filename must be 1..256 bytes";
        return false;
    }
    for (unsigned char ch : rel) {
        if (ch < 0x20 || ch == 0x7f || ch == ':') {
            reason = "invalid character in manifest member filename";
            return false;
        }
    }
    if (rel[0] == '/' || rel[0] == '\\' || Glib::path_is_absolute(rel)) {
        reason = "manifest member filename must be relative";
        return false;
    }
    size_t pos = 0;
    while (pos <= rel.size()) {
        size_t sep = rel.find_first_of("/\\", pos);
        if (sep == std::string::npos) {
            sep = rel.size();
        }
        const std::string seg = rel.substr(pos, sep - pos);
        if (seg.empty() || seg == "." || seg == "..") {
            reason = "manifest member filename contains disallowed path segment";
            return false;
        }
#if defined(WIN32) || defined(_WIN32)
        if (isWindowsReservedDeviceSegment(seg)) {
            reason = "manifest member filename uses reserved device name";
            return false;
        }
#endif
        if (sep == rel.size()) {
            break;
        }
        pos = sep + 1;
    }
    return true;
}

bool canonicalizeDirectoryPath(const Glib::ustring &dirPath,
                               Glib::ustring &canonicalOut)
{
    const std::string &raw = dirPath.raw();
    std::string badReason;
    if (isDisallowedNetworkOrDevicePath(raw, badReason)) {
        return false;
    }
#if defined(WIN32) || defined(_WIN32)
    std::wstring wpath;
    if (!utf8ToWide(raw, wpath)) {
        return false;
    }
    const DWORD attrs = GetFileAttributesW(wpath.c_str());
    if (attrs == INVALID_FILE_ATTRIBUTES ||
        (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 ||
        (attrs & FILE_ATTRIBUTE_DEVICE) != 0) {
        return false;
    }
    HANDLE h = CreateFileW(
        wpath.c_str(), FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
        OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        return false;
    }
    const DWORD needed = GetFinalPathNameByHandleW(
        h, nullptr, 0, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    if (needed == 0) {
        CloseHandle(h);
        return false;
    }
    std::wstring finalW(needed, L'\0');
    const DWORD got = GetFinalPathNameByHandleW(
        h, &finalW[0], needed, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    CloseHandle(h);
    if (got == 0 || got >= needed) {
        return false;
    }
    finalW.resize(got);
    std::string utf8Canon;
    if (!normalizeWinFinalPath(finalW, utf8Canon)) {
        return false;
    }
    canonicalOut = Glib::ustring(utf8Canon);
    return true;
#else
    struct stat st;
    if (::stat(raw.c_str(), &st) != 0 || !S_ISDIR(st.st_mode)) {
        return false;
    }
    char *rp = ::realpath(raw.c_str(), nullptr);
    if (!rp) {
        return false;
    }
    canonicalOut = Glib::ustring(rp);
    std::free(rp);
    return true;
#endif
}

bool canonicalizeRegularFilePath(const Glib::ustring &filePath,
                                 Glib::ustring &canonicalOut,
                                 PrintProjectionError &err)
{
    const std::string &raw = filePath.raw();
    if (raw.empty()) {
        err.set("stock_missing", "empty stock path");
        return false;
    }
    std::string badReason;
    if (isDisallowedNetworkOrDevicePath(raw, badReason)) {
        err.set("stock_invalid", badReason + ": " + raw);
        return false;
    }
#if defined(WIN32) || defined(_WIN32)
    std::wstring wpath;
    if (!utf8ToWide(raw, wpath)) {
        err.set("stock_invalid", "invalid UTF-8 file path");
        return false;
    }
    HANDLE h = CreateFileW(
        wpath.c_str(), FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        const DWORD le = GetLastError();
        if (le == ERROR_FILE_NOT_FOUND || le == ERROR_PATH_NOT_FOUND) {
            err.set("stock_missing", "file not found: " + raw);
        } else {
            err.set("stock_invalid", "cannot open file attributes: " + raw);
        }
        return false;
    }
    if (GetFileType(h) != FILE_TYPE_DISK) {
        CloseHandle(h);
        err.set("stock_invalid", "path is not a regular disk file: " + raw);
        return false;
    }
    BY_HANDLE_FILE_INFORMATION fi;
    if (!GetFileInformationByHandle(h, &fi) ||
        (fi.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE)) != 0) {
        CloseHandle(h);
        err.set("stock_invalid", "path is not a regular file: " + raw);
        return false;
    }
    const DWORD needed = GetFinalPathNameByHandleW(
        h, nullptr, 0, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    if (needed == 0) {
        CloseHandle(h);
        err.set("stock_invalid", "cannot resolve canonical path: " + raw);
        return false;
    }
    std::wstring finalW(needed, L'\0');
    const DWORD got = GetFinalPathNameByHandleW(
        h, &finalW[0], needed, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    CloseHandle(h);
    if (got == 0 || got >= needed) {
        err.set("stock_invalid", "cannot resolve canonical path: " + raw);
        return false;
    }
    finalW.resize(got);
    std::string utf8Canon;
    if (!normalizeWinFinalPath(finalW, utf8Canon)) {
        err.set("stock_invalid",
                "resolved path points to UNC, network, or non-local volume: " +
                    raw);
        return false;
    }
    canonicalOut = Glib::ustring(utf8Canon);
    return true;
#else
    struct stat st;
    if (::stat(raw.c_str(), &st) != 0) {
        if (errno == ENOENT || errno == ENOTDIR) {
            err.set("stock_missing", "file not found: " + raw);
        } else {
            err.set("stock_invalid", "cannot access file: " + raw);
        }
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        err.set("stock_invalid", "path is not a regular file: " + raw);
        return false;
    }
    char *rp = ::realpath(raw.c_str(), nullptr);
    if (!rp) {
        err.set("stock_invalid", "cannot resolve canonical path: " + raw);
        return false;
    }
    std::string canon(rp);
    std::free(rp);
    canonicalOut = Glib::ustring(canon);
    return true;
#endif
}

bool isCanonicalPathInsideRoot(const Glib::ustring &canonicalFile,
                               const Glib::ustring &canonicalRoot)
{
#if defined(WIN32) || defined(_WIN32)
    std::wstring fW, rW;
    if (!utf8ToWide(canonicalFile.raw(), fW) ||
        !utf8ToWide(canonicalRoot.raw(), rW)) {
        return false;
    }
    for (wchar_t &c : fW) {
        if (c == L'/') {
            c = L'\\';
        }
    }
    for (wchar_t &c : rW) {
        if (c == L'/') {
            c = L'\\';
        }
    }
    while (rW.size() > 3 && rW.back() == L'\\') {
        rW.pop_back();
    }
    if (rW.empty() || fW.size() <= rW.size()) {
        return false;
    }
    if (CompareStringOrdinal(fW.c_str(), static_cast<int>(rW.size()),
                             rW.c_str(), static_cast<int>(rW.size()),
                             TRUE) != CSTR_EQUAL) {
        return false;
    }
    if (rW.back() == L'\\') {
        return fW.size() > rW.size();
    }
    return fW[rW.size()] == L'\\';
#else
    std::string f = canonicalFile.raw();
    std::string r = canonicalRoot.raw();
    while (r.size() > 1 && r.back() == '/') {
        r.pop_back();
    }
    if (r.empty() || f.size() <= r.size()) {
        return false;
    }
    if (f.compare(0, r.size(), r) != 0) {
        return false;
    }
    if (r == "/") {
        return f.size() > 1;
    }
    return f[r.size()] == '/';
#endif
}

bool isCanonicalPathEqual(const Glib::ustring &a, const Glib::ustring &b)
{
#if defined(WIN32) || defined(_WIN32)
    std::wstring aW, bW;
    if (!utf8ToWide(a.raw(), aW) || !utf8ToWide(b.raw(), bW)) {
        return false;
    }
    for (wchar_t &c : aW) {
        if (c == L'/') {
            c = L'\\';
        }
    }
    for (wchar_t &c : bW) {
        if (c == L'/') {
            c = L'\\';
        }
    }
    while (aW.size() > 3 && aW.back() == L'\\') {
        aW.pop_back();
    }
    while (bW.size() > 3 && bW.back() == L'\\') {
        bW.pop_back();
    }
    if (aW.size() != bW.size()) {
        return false;
    }
    return CompareStringOrdinal(aW.c_str(), static_cast<int>(aW.size()),
                                bW.c_str(), static_cast<int>(bW.size()),
                                TRUE) == CSTR_EQUAL;
#else
    return a.raw() == b.raw();
#endif
}

thread_local const PrintStockAccessPolicy *tlsPrintStockAccessPolicy = nullptr;

bool checkCanonicalPathAgainstPolicy(
    const Glib::ustring &canonFile,
    const PrintStockAccessPolicy *accessPolicy,
    const std::string &origRaw, PrintProjectionError &err)
{
    const PrintStockAccessPolicy *policy =
        accessPolicy ? accessPolicy : tlsPrintStockAccessPolicy;
    if (!policy || !policy->enforced) {
        return true;
    }
    for (const auto &root : policy->roots) {
        if (root.empty()) {
            continue;
        }
        Glib::ustring canonRoot;
        if (canonicalizeDirectoryPath(root, canonRoot) &&
            isCanonicalPathInsideRoot(canonFile, canonRoot)) {
            return true;
        }
    }
    for (const auto &exactFile : policy->exactFiles) {
        if (exactFile.empty()) {
            continue;
        }
        Glib::ustring canonExact;
        PrintProjectionError ignoredErr;
        if (canonicalizeRegularFilePath(exactFile, canonExact, ignoredErr) &&
            isCanonicalPathEqual(canonFile, canonExact)) {
            return true;
        }
    }
    err.set("stock_invalid",
            "stock path is outside authorized directories: " + origRaw);
    return false;
}

// Single-handle atomic open -> local-disk regular-file verify -> canonical
// handle path resolution -> PrintStockAccessPolicy check -> full-buffer read.
// Eliminates check-by-path then open-by-path TOCTOU races.
bool openAndReadAuthorizedLocalFile(
    const Glib::ustring &path, const PrintStockAccessPolicy *accessPolicy,
    size_t maxBytes, std::string &outBytes, Glib::ustring &canonicalOut,
    PrintProjectionError &err)
{
    err.clear();
    outBytes.clear();
    canonicalOut.clear();

    const std::string &raw = path.raw();
    if (raw.empty()) {
        err.set("stock_missing", "empty stock path");
        return false;
    }
    std::string badReason;
    if (isDisallowedNetworkOrDevicePath(raw, badReason)) {
        err.set("stock_invalid", badReason + ": " + raw);
        return false;
    }

#if defined(WIN32) || defined(_WIN32)
    std::wstring wpath;
    if (!utf8ToWide(raw, wpath)) {
        err.set("stock_invalid", "invalid UTF-8 file path");
        return false;
    }
    HANDLE h = CreateFileW(
        wpath.c_str(), GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        const DWORD le = GetLastError();
        if (le == ERROR_FILE_NOT_FOUND || le == ERROR_PATH_NOT_FOUND) {
            err.set("stock_missing", "file not found: " + raw);
        } else {
            err.set("stock_invalid", "cannot open file: " + raw);
        }
        return false;
    }
    struct WinHandleGuard {
        HANDLE h;
        ~WinHandleGuard() { CloseHandle(h); }
    } hGuard{h};

    if (GetFileType(h) != FILE_TYPE_DISK) {
        err.set("stock_invalid", "path is not a regular disk file: " + raw);
        return false;
    }
    BY_HANDLE_FILE_INFORMATION fi;
    if (!GetFileInformationByHandle(h, &fi) ||
        (fi.dwFileAttributes &
         (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE)) != 0) {
        err.set("stock_invalid", "path is not a regular file: " + raw);
        return false;
    }
    const DWORD needed = GetFinalPathNameByHandleW(
        h, nullptr, 0, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    if (needed == 0) {
        err.set("stock_invalid", "cannot resolve canonical path: " + raw);
        return false;
    }
    std::wstring finalW(needed, L'\0');
    const DWORD got = GetFinalPathNameByHandleW(
        h, &finalW[0], needed, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    if (got == 0 || got >= needed) {
        err.set("stock_invalid", "cannot resolve canonical path: " + raw);
        return false;
    }
    finalW.resize(got);
    std::string utf8Canon;
    if (!normalizeWinFinalPath(finalW, utf8Canon)) {
        err.set("stock_invalid",
                "resolved path points to UNC, network, or non-local volume: " +
                    raw);
        return false;
    }
    canonicalOut = Glib::ustring(utf8Canon);
    if (!checkCanonicalPathAgainstPolicy(canonicalOut, accessPolicy, raw,
                                         err)) {
        return false;
    }
    const uint64_t sz =
        (static_cast<uint64_t>(fi.nFileSizeHigh) << 32) | fi.nFileSizeLow;
    if (sz > maxBytes) {
        err.set("stock_invalid",
                "file exceeds 4 MiB limit (" + std::to_string(sz) + " bytes)");
        return false;
    }
    outBytes.reserve(static_cast<size_t>(sz));
    char buf[65536];
    DWORD bytesRead = 0;
    while (true) {
        if (!ReadFile(h, buf, sizeof(buf), &bytesRead, nullptr)) {
            err.set("stock_invalid", "read error on file: " + raw);
            return false;
        }
        if (bytesRead == 0) {
            break;
        }
        if (outBytes.size() + bytesRead > maxBytes) {
            err.set("stock_invalid", "file exceeds 4 MiB limit");
            return false;
        }
        outBytes.append(buf, bytesRead);
    }
    return true;
#else
    int openFlags = O_RDONLY | O_NONBLOCK;
#ifdef O_CLOEXEC
    openFlags |= O_CLOEXEC;
#endif
    const int fd = ::open(raw.c_str(), openFlags);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENOTDIR) {
            err.set("stock_missing", "file not found: " + raw);
        } else {
            err.set("stock_invalid", "cannot open file: " + raw);
        }
        return false;
    }
    struct FdGuard {
        int fd;
        ~FdGuard() { ::close(fd); }
    } fdGuard{fd};

    struct stat st;
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        err.set("stock_invalid", "path is not a regular file: " + raw);
        return false;
    }

    std::string canon;
#if defined(__linux__)
    {
        char linkBuf[PATH_MAX + 1];
        const std::string procFd = "/proc/self/fd/" + std::to_string(fd);
        const ssize_t n = ::readlink(procFd.c_str(), linkBuf, PATH_MAX);
        if (n > 0 && n < PATH_MAX) {
            linkBuf[n] = '\0';
            std::string candidate(linkBuf, static_cast<size_t>(n));
            const std::string delSuffix = " (deleted)";
            if (candidate.size() < delSuffix.size() ||
                candidate.compare(candidate.size() - delSuffix.size(),
                                  delSuffix.size(), delSuffix) != 0) {
                struct stat st2;
                if (::stat(candidate.c_str(), &st2) == 0 &&
                    st2.st_dev == st.st_dev && st2.st_ino == st.st_ino) {
                    canon = std::move(candidate);
                }
            }
        }
    }
#elif defined(__APPLE__)
    {
        char pathBuf[PATH_MAX];
        if (::fcntl(fd, F_GETPATH, pathBuf) == 0) {
            struct stat st2;
            if (::stat(pathBuf, &st2) == 0 && st2.st_dev == st.st_dev &&
                st2.st_ino == st.st_ino) {
                canon = pathBuf;
            }
        }
    }
#endif
    if (canon.empty()) {
        char *rp = ::realpath(raw.c_str(), nullptr);
        if (!rp) {
            err.set("stock_invalid", "cannot resolve canonical path: " + raw);
            return false;
        }
        std::string candidate(rp);
        std::free(rp);
        struct stat st2;
        if (::stat(candidate.c_str(), &st2) != 0 ||
            st2.st_dev != st.st_dev || st2.st_ino != st.st_ino) {
            err.set("stock_invalid",
                    "file changed during canonicalization: " + raw);
            return false;
        }
        canon = std::move(candidate);
    }

    canonicalOut = Glib::ustring(canon);
    if (!checkCanonicalPathAgainstPolicy(canonicalOut, accessPolicy, raw,
                                         err)) {
        return false;
    }

    if (st.st_size < 0 || static_cast<uint64_t>(st.st_size) > maxBytes) {
        err.set("stock_invalid",
                "file exceeds 4 MiB limit (" + std::to_string(st.st_size) +
                    " bytes)");
        return false;
    }
    outBytes.reserve(static_cast<size_t>(st.st_size));
    char buf[65536];
    while (true) {
        const ssize_t got = ::read(fd, buf, sizeof(buf));
        if (got < 0) {
            if (errno == EINTR) {
                continue;
            }
            err.set("stock_invalid", "read error on file: " + raw);
            return false;
        }
        if (got == 0) {
            break;
        }
        if (outBytes.size() + static_cast<size_t>(got) > maxBytes) {
            err.set("stock_invalid", "file exceeds 4 MiB limit");
            return false;
        }
        outBytes.append(buf, static_cast<size_t>(got));
    }
    return true;
#endif
}

int hexDigitVal(char ch)
{
    if (ch >= '0' && ch <= '9') {
        return ch - '0';
    }
    if (ch >= 'a' && ch <= 'f') {
        return 10 + (ch - 'a');
    }
    if (ch >= 'A' && ch <= 'F') {
        return 10 + (ch - 'A');
    }
    return -1;
}

bool checkJsonNestingAndSyntaxPrecheck(const std::string &raw, int maxDepth,
                                       bool rejectControlEscapes,
                                       std::string &errMsg)
{
    if (raw.empty()) {
        errMsg = "empty JSON document";
        return false;
    }
    if (raw.find('\0') != std::string::npos) {
        errMsg = "embedded NUL byte in JSON";
        return false;
    }
    if (!g_utf8_validate(raw.data(), static_cast<gssize>(raw.size()),
                         nullptr)) {
        errMsg = "invalid UTF-8 encoding";
        return false;
    }
    int depth = 0;
    bool inStr = false;
    for (size_t i = 0; i < raw.size(); ++i) {
        const unsigned char ch = static_cast<unsigned char>(raw[i]);
        if (inStr) {
            if (ch < 0x20 || ch == 0x7f) {
                errMsg = "unescaped control character in JSON string";
                return false;
            }
            if (ch == '\\') {
                if (i + 1 >= raw.size()) {
                    errMsg = "unterminated escape in JSON string";
                    return false;
                }
                const char next = raw[i + 1];
                if (next == 'u') {
                    if (i + 5 >= raw.size()) {
                        errMsg = "truncated \\uXXXX escape in JSON string";
                        return false;
                    }
                    int d0 = hexDigitVal(raw[i + 2]);
                    int d1 = hexDigitVal(raw[i + 3]);
                    int d2 = hexDigitVal(raw[i + 4]);
                    int d3 = hexDigitVal(raw[i + 5]);
                    if (d0 < 0 || d1 < 0 || d2 < 0 || d3 < 0) {
                        errMsg = "invalid hex digits in \\uXXXX escape";
                        return false;
                    }
                    const unsigned int cp =
                        (static_cast<unsigned int>(d0) << 12) |
                        (static_cast<unsigned int>(d1) << 8) |
                        (static_cast<unsigned int>(d2) << 4) |
                        static_cast<unsigned int>(d3);
                    if (cp == 0) {
                        errMsg = "escaped NUL (\\u0000) not allowed in JSON string";
                        return false;
                    }
                    if (rejectControlEscapes &&
                        (cp < 0x20 || cp == 0x7f ||
                         (cp >= 0x80 && cp <= 0x9f))) {
                        errMsg = "escaped control character not allowed in JSON string";
                        return false;
                    }
                    i += 5;
                } else {
                    if (rejectControlEscapes &&
                        (next == 'b' || next == 'f' || next == 'n' ||
                         next == 'r' || next == 't')) {
                        errMsg = "control character escape not allowed in JSON string";
                        return false;
                    }
                    i += 1;
                }
            } else if (ch == '"') {
                inStr = false;
            }
            continue;
        }
        if (ch == '"') {
            inStr = true;
        } else if (ch == '{' || ch == '[') {
            ++depth;
            if (depth > maxDepth) {
                errMsg = "JSON nesting depth exceeds " +
                         std::to_string(maxDepth);
                return false;
            }
        } else if (ch == '}' || ch == ']') {
            --depth;
        }
    }
    return true;
}

bool checkNoDuplicateKeysAndDepth(const cJSON *node, int depth, int maxDepth,
                                  const std::string &path, std::string &errMsg)
{
    if (!node) {
        return true;
    }
    if (depth > maxDepth) {
        errMsg = path + ": nesting depth exceeds " + std::to_string(maxDepth);
        return false;
    }
    if (cJSON_IsObject(node)) {
        std::unordered_set<std::string> seen;
        for (const cJSON *ch = node->child; ch; ch = ch->next) {
            const std::string k = ch->string ? ch->string : "";
            if (!seen.insert(k).second) {
                errMsg = path + "." + k + ": duplicate object key";
                return false;
            }
            if (!checkNoDuplicateKeysAndDepth(
                    ch, depth + 1, maxDepth,
                    path.empty() ? k : (path + "." + k), errMsg)) {
                return false;
            }
        }
    } else if (cJSON_IsArray(node)) {
        int idx = 0;
        for (const cJSON *ch = node->child; ch; ch = ch->next, ++idx) {
            if (!checkNoDuplicateKeysAndDepth(
                    ch, depth + 1, maxDepth,
                    path + "[" + std::to_string(idx) + "]", errMsg)) {
                return false;
            }
        }
    }
    return true;
}

bool checkObjectKeys(const cJSON *obj, const std::string &path,
                     const std::set<std::string> &required,
                     const std::set<std::string> &optional,
                     std::string &errMsg)
{
    if (!cJSON_IsObject(obj)) {
        errMsg = path + ": expected JSON object";
        return false;
    }
    std::set<std::string> present;
    for (const cJSON *ch = obj->child; ch; ch = ch->next) {
        const std::string k = ch->string ? ch->string : "";
        if (required.find(k) == required.end() &&
            optional.find(k) == optional.end()) {
            errMsg = path + "." + k + ": unknown key";
            return false;
        }
        present.insert(k);
    }
    for (const auto &rk : required) {
        if (present.find(rk) == present.end()) {
            errMsg = path + "." + rk + ": missing required key";
            return false;
        }
    }
    return true;
}

bool readValidString(const cJSON *obj, const char *key, const std::string &path,
                     std::string &out, std::string &errMsg)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(obj, key);
    if (!item || !cJSON_IsString(item) || !item->valuestring) {
        errMsg = path + "." + key + ": expected string";
        return false;
    }
    std::string s(item->valuestring);
    if (s.empty() || s.size() > 4096) {
        errMsg = path + "." + key + ": string must be 1..4096 UTF-8 bytes";
        return false;
    }
    for (unsigned char ch : s) {
        if (ch < 0x20 || ch == 0x7f) {
            errMsg = path + "." + key + ": control characters not allowed";
            return false;
        }
    }
    out = std::move(s);
    return true;
}

bool readFiniteDouble(const cJSON *item, const std::string &path, double &out,
                      std::string &errMsg)
{
    if (!item || !cJSON_IsNumber(item) || !std::isfinite(item->valuedouble)) {
        errMsg = path + ": expected finite number";
        return false;
    }
    out = item->valuedouble;
    return true;
}

bool readDoubleArrayExact(const cJSON *arr, const std::string &path,
                          size_t expectedLen, std::vector<double> &out,
                          double lo, double hi, bool loExclusive,
                          std::string &errMsg)
{
    if (!arr || !cJSON_IsArray(arr)) {
        errMsg = path + ": expected array";
        return false;
    }
    const int n = cJSON_GetArraySize(arr);
    if (n != static_cast<int>(expectedLen)) {
        errMsg = path + ": expected length " + std::to_string(expectedLen) +
                 ", got " + std::to_string(n);
        return false;
    }
    out.resize(expectedLen);
    int i = 0;
    for (const cJSON *ch = arr->child; ch; ch = ch->next, ++i) {
        double v = 0.0;
        if (!readFiniteDouble(ch, path + "[" + std::to_string(i) + "]", v,
                              errMsg)) {
            return false;
        }
        const bool loOk = loExclusive ? (v > lo) : (v >= lo);
        if (!loOk || v > hi) {
            errMsg = path + "[" + std::to_string(i) + "]: value out of range";
            return false;
        }
        out[i] = v;
    }
    return true;
}

bool readVec3(const cJSON *arr, const std::string &path, double out[3],
              double lo, double hi, std::string &errMsg)
{
    std::vector<double> v;
    if (!readDoubleArrayExact(arr, path, 3, v, lo, hi, false, errMsg)) {
        return false;
    }
    for (int i = 0; i < 3; ++i) {
        out[i] = v[i];
    }
    return true;
}

bool readMat3(const cJSON *arr, const std::string &path, double out[3][3],
              double lo, double hi, bool normalizeRows, std::string &errMsg)
{
    if (!arr || !cJSON_IsArray(arr) || cJSON_GetArraySize(arr) != 3) {
        errMsg = path + ": expected 3x3 matrix";
        return false;
    }
    int r = 0;
    for (const cJSON *row = arr->child; row; row = row->next, ++r) {
        if (!readVec3(row, path + "[" + std::to_string(r) + "]", out[r], lo, hi,
                      errMsg)) {
            return false;
        }
        if (normalizeRows) {
            const double sum = out[r][0] + out[r][1] + out[r][2];
            if (std::fabs(sum - 1.0) > 1e-6) {
                errMsg = path + "[" + std::to_string(r) +
                         "]: row sum must be 1 within 1e-6";
                return false;
            }
            out[r][0] /= sum;
            out[r][1] /= sum;
            out[r][2] /= sum;
        }
    }
    return true;
}

bool readSpectralA3(const cJSON *arr, const std::string &path,
                    std::vector<double> out[3], double lo, double hi,
                    std::string &errMsg)
{
    if (!arr || !cJSON_IsArray(arr) || cJSON_GetArraySize(arr) != 3) {
        errMsg = path + ": expected 3 spectral arrays";
        return false;
    }
    int c = 0;
    for (const cJSON *ch = arr->child; ch; ch = ch->next, ++c) {
        if (!readDoubleArrayExact(ch, path + "[" + std::to_string(c) + "]",
                                  PrintStock::SPECTRAL_N, out[c], lo, hi, false,
                                  errMsg)) {
            return false;
        }
    }
    return true;
}

bool isValidId(const std::string &id)
{
    if (id.empty() || id.size() > 64) {
        return false;
    }
    for (unsigned char ch : id) {
        if (!((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') ||
              ch == '_')) {
            return false;
        }
    }
    return true;
}

// Resolve SPD pointer & hash for a given view string
bool resolveViewSpd(const PrintStock &stock, const SpectralStandards &stdSpec,
                    const std::string &resolvedView, const double *&spdOut,
                    std::string &spdHashOut, PrintProjectionError &err)
{
    if (resolvedView == "xenon") {
        spdOut = stdSpec.xenon.data();
        spdHashOut = stdSpec.xenonSha256;
        return true;
    }
    if (resolvedView == "d50") {
        spdOut = stdSpec.d50.data();
        spdHashOut = stdSpec.d50Sha256;
        return true;
    }
    if (resolvedView == "d65") {
        spdOut = stdSpec.d65.data();
        spdHashOut = stdSpec.d65Sha256;
        return true;
    }
    if (resolvedView == "embedded") {
        if (stock.embeddedSpd.size() != PrintStock::SPECTRAL_N) {
            err.set("unsupported_view",
                    "stock has no embedded viewing illuminant SPD");
            return false;
        }
        spdOut = stock.embeddedSpd.data();
        spdHashOut = stock.embeddedSpdSha256;
        return true;
    }
    err.set("unsupported_view", "unsupported spectral view: " + resolvedView);
    return false;
}

// Compute media white J(0) and Bradford CAT T(A(0) -> P_D50)
bool computeSpectralWhiteAndCAT(const PrintStock &stock,
                                const SpectralStandards &stdSpec,
                                const double *L, double &Jy0,
                                double T_cat[3][3], PrintProjectionError &err)
{
    constexpr int N = PrintStock::SPECTRAL_N;
    double J0[3] = {0.0, 0.0, 0.0};
    for (int k = 0; k < N; ++k) {
        const double wk = (k == 0 || k == N - 1) ? 0.5 : 1.0;
        double Q0 = 0.0;
        switch (stock.modelType) {
        case PrintStock::ModelType::Transmission:
            Q0 = std::pow(10.0, -stock.baseSpec[k]);
            break;
        case PrintStock::ModelType::Reflection:
            Q0 = stock.baseSpec[k];
            break;
        case PrintStock::ModelType::KM: {
            const double K = stock.kmK0[k];
            const double S = stock.kmS0[k];
            const double a = K / S;
            const double rInf = 1.0 / (1.0 + a + std::sqrt(a * a + 2.0 * a));
            const double eta = stock.kmSpecularIncluded ? 1.0 : 0.0;
            Q0 = eta * stock.kmK1 +
                 (1.0 - stock.kmK1) * (1.0 - stock.kmK2) * rInf /
                     (1.0 - stock.kmK2 * rInf);
            break;
        }
        case PrintStock::ModelType::Primaries:
        default:
            err.set("invalid_projection",
                    "spectral white called for non-spectral model");
            return false;
        }
        const double wLQ = wk * L[k] * Q0;
        if (!std::isfinite(wLQ)) {
            err.set("stock_invalid", "non-finite spectral white sample");
            return false;
        }
        J0[0] += wLQ * stdSpec.cieX[k];
        J0[1] += wLQ * stdSpec.cieY[k];
        J0[2] += wLQ * stdSpec.cieZ[k];
    }
    if (!std::isfinite(J0[0]) || !std::isfinite(J0[1]) ||
        !std::isfinite(J0[2]) || J0[1] <= 1e-12) {
        err.set("stock_invalid", "degenerate media white Y <= 0");
        return false;
    }
    Jy0 = J0[1];
    const double W[3] = {J0[0] / Jy0, 1.0, J0[2] / Jy0};
    if (!computeBradfordCAT(W, PCS_D50, T_cat)) {
        err.set("stock_invalid",
                "invalid media white Bradford cone response");
        return false;
    }
    return true;
}

// Bake a 65^3 or 129^3 D50 PCS XYZ LUT U(n)
bool bakeSpectralLUT(const PrintStock &stock, const SpectralStandards &stdSpec,
                     const std::string &resolvedView, PrintLUT3D &outLut,
                     PrintProjectionError &err)
{
    const double *L = nullptr;
    std::string spdHash;
    if (!resolveViewSpd(stock, stdSpec, resolvedView, L, spdHash, err)) {
        return false;
    }
    double Jy0 = 0.0;
    double T_cat[3][3];
    if (!computeSpectralWhiteAndCAT(stock, stdSpec, L, Jy0, T_cat, err)) {
        return false;
    }
    const double invJy0 = 1.0 / Jy0;

    // Combine T_cat * invJy0 directly into effective weighted CMFs per wavelength
    // so U(n) = sum_k Q_k(n) * [effX[k], effY[k], effZ[k]]
    constexpr int SPEC_N = PrintStock::SPECTRAL_N;
    double effC[3][SPEC_N];
    for (int k = 0; k < SPEC_N; ++k) {
        const double wk = (k == 0 || k == SPEC_N - 1) ? 0.5 : 1.0;
        double baseQ = 1.0;
        if (stock.modelType == PrintStock::ModelType::Transmission) {
            baseQ = std::pow(10.0, -stock.baseSpec[k]);
        } else if (stock.modelType == PrintStock::ModelType::Reflection) {
            baseQ = stock.baseSpec[k];
        }
        const double scale = wk * L[k] * baseQ * invJy0;
        const double Ck[3] = {stdSpec.cieX[k] * scale, stdSpec.cieY[k] * scale,
                              stdSpec.cieZ[k] * scale};
        double tCk[3];
        mat3Vec(T_cat, Ck, tCk);
        effC[0][k] = tCk[0];
        effC[1][k] = tCk[1];
        effC[2][k] = tCk[2];
    }

    const int G = stock.gridSize;
    const double invS = 1.0 / double(G - 1);
    outLut.gridSize = G;
    outLut.data.resize(size_t(G) * G * G * 3);

    if (stock.modelType == PrintStock::ModelType::Transmission ||
        stock.modelType == PrintStock::ModelType::Reflection) {
        // Precompute axis factors 10^(-(i/(G-1)) * deltaD_j(lambda))
        std::vector<double> axisFactor(size_t(3) * G * SPEC_N);
        auto af = [&](int j, int i) -> double * {
            return &axisFactor[(size_t(j) * G + i) * SPEC_N];
        };
        for (int j = 0; j < 3; ++j) {
            for (int i = 0; i < G; ++i) {
                const double n = i * invS;
                double *dst = af(j, i);
                if (i == 0) {
                    std::fill(dst, dst + SPEC_N, 1.0);
                } else {
                    for (int k = 0; k < SPEC_N; ++k) {
                        dst[k] = std::pow(10.0, -n * stock.deltaD[j][k]);
                    }
                }
            }
        }

#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 4)
#endif
        for (int i0 = 0; i0 < G; ++i0) {
            double rowF[SPEC_N];
            const double *f0 = af(0, i0);
            for (int i1 = 0; i1 < G; ++i1) {
                const double *f1 = af(1, i1);
                for (int k = 0; k < SPEC_N; ++k) {
                    rowF[k] = f0[k] * f1[k];
                }
                for (int i2 = 0; i2 < G; ++i2) {
                    const double *f2 = af(2, i2);
                    double u0 = 0.0, u1 = 0.0, u2 = 0.0;
                    for (int k = 0; k < SPEC_N; ++k) {
                        const double q = rowF[k] * f2[k];
                        u0 += q * effC[0][k];
                        u1 += q * effC[1][k];
                        u2 += q * effC[2][k];
                    }
                    const size_t idx =
                        ((size_t(i0) * G + i1) * G + i2) * 3;
                    outLut.data[idx + 0] = static_cast<float>(u0);
                    outLut.data[idx + 1] = static_cast<float>(u1);
                    outLut.data[idx + 2] = static_cast<float>(u2);
                }
            }
        }
    } else if (stock.modelType == PrintStock::ModelType::KM) {
        const double k1 = stock.kmK1;
        const double k2 = stock.kmK2;
        const double etaK1 = stock.kmSpecularIncluded ? k1 : 0.0;
        const double c12 = (1.0 - k1) * (1.0 - k2);

#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 4)
#endif
        for (int i0 = 0; i0 < G; ++i0) {
            const double n0 = i0 * invS;
            for (int i1 = 0; i1 < G; ++i1) {
                const double n1 = i1 * invS;
                double K01[SPEC_N], S01[SPEC_N];
                for (int k = 0; k < SPEC_N; ++k) {
                    K01[k] = stock.kmK0[k] + n0 * stock.kmK[0][k] +
                             n1 * stock.kmK[1][k];
                    S01[k] = stock.kmS0[k] + n0 * stock.kmS[0][k] +
                             n1 * stock.kmS[1][k];
                }
                for (int i2 = 0; i2 < G; ++i2) {
                    const double n2 = i2 * invS;
                    double u0 = 0.0, u1 = 0.0, u2 = 0.0;
                    for (int k = 0; k < SPEC_N; ++k) {
                        const double K = K01[k] + n2 * stock.kmK[2][k];
                        const double S = S01[k] + n2 * stock.kmS[2][k];
                        const double a = K / S;
                        const double rInf =
                            1.0 / (1.0 + a + std::sqrt(a * a + 2.0 * a));
                        const double q =
                            etaK1 + c12 * rInf / (1.0 - k2 * rInf);
                        u0 += q * effC[0][k];
                        u1 += q * effC[1][k];
                        u2 += q * effC[2][k];
                    }
                    const size_t idx =
                        ((size_t(i0) * G + i1) * G + i2) * 3;
                    outLut.data[idx + 0] = static_cast<float>(u0);
                    outLut.data[idx + 1] = static_cast<float>(u1);
                    outLut.data[idx + 2] = static_cast<float>(u2);
                }
            }
        }
    }

    // Verify all nodes finite
    for (float v : outLut.data) {
        if (!std::isfinite(v)) {
            err.set("stock_invalid", "non-finite node produced during LUT bake");
            return false;
        }
    }
    return true;
}

// ============================================================================
// Thread-safe 64 MiB LRU LUT cache with single-flight building & pinned tracking
// ============================================================================
struct LUTCache {
    static constexpr size_t MAX_BYTES = 64u * 1024u * 1024u;

    struct Entry {
        std::string key;
        std::shared_ptr<const PrintLUT3D> lut;
        size_t bytes = 0;
    };

    std::mutex mtx;
    std::condition_variable cv;
    std::list<Entry> lru; // front = MRU, back = LRU
    std::unordered_map<std::string, std::list<Entry>::iterator> map;
    std::set<std::string> building;
    size_t totalBytes = 0;
    std::atomic<size_t> bakeCount{0};

    // Evict ONLY unpinned (use_count() == 1) LRU entries until budget fits
    // or no unpinned entries remain. Pinned entries (use_count() > 1) are
    // never evicted while a render holds a shared_ptr to them.
    void evictUnpinnedLocked(size_t incomingBytes)
    {
        if (totalBytes + incomingBytes <= MAX_BYTES) {
            return;
        }
        auto it = lru.end();
        while (totalBytes + incomingBytes > MAX_BYTES && it != lru.begin()) {
            --it;
            if (it->lut.use_count() == 1) {
                totalBytes -= it->bytes;
                map.erase(it->key);
                it = lru.erase(it);
            }
        }
    }

    std::shared_ptr<const PrintLUT3D>
    getOrBake(const std::string &key, const PrintStock &stock,
              const SpectralStandards &stdSpec, const std::string &resolvedView,
              PrintProjectionError &err)
    {
        std::unique_lock<std::mutex> lock(mtx);
        std::set<std::string>::iterator buildIt;
        while (true) {
            auto it = map.find(key);
            if (it != map.end()) {
                lru.splice(lru.begin(), lru, it->second);
                auto hit = it->second->lut;
                evictUnpinnedLocked(0);
                return hit;
            }
            auto ins = building.insert(key);
            if (ins.second) {
                buildIt = ins.first;
                break;
            }
            cv.wait(lock);
        }

        // Allocation-free RAII scope guard holding the exact iterator returned
        // by building.insert(key). Remains armed through lru+map publication so
        // ANY exception (including std::bad_alloc during bake or publication)
        // erases the in-flight reservation and wakes all waiters without
        // allocating or stranding keys.
        struct BuildingGuard {
            std::unique_lock<std::mutex> &lk;
            std::condition_variable &c;
            std::set<std::string> &b;
            std::set<std::string>::iterator it;
            bool armed;
            BuildingGuard(std::unique_lock<std::mutex> &lkIn,
                          std::condition_variable &cvIn,
                          std::set<std::string> &bIn,
                          std::set<std::string>::iterator itIn) noexcept
                : lk(lkIn), c(cvIn), b(bIn), it(itIn), armed(true)
            {
            }
            ~BuildingGuard() noexcept
            {
                if (armed) {
                    if (!lk.owns_lock()) {
                        lk.lock();
                    }
                    b.erase(it);
                    c.notify_all();
                }
            }
        } guard(lock, cv, building, buildIt);

        lock.unlock();

        auto lut = std::make_shared<PrintLUT3D>();
        const bool ok = bakeSpectralLUT(stock, stdSpec, resolvedView, *lut, err);

        lock.lock();
        if (ok) {
            const size_t sz = lut->bytes();
            Entry entry;
            entry.key = key;
            entry.lut = lut;
            entry.bytes = sz;
            lru.push_front(std::move(entry));
            const auto nodeIt = lru.begin();
            try {
                map.emplace(nodeIt->key, nodeIt);
            } catch (...) {
                lru.erase(nodeIt);
                throw;
            }
            totalBytes += sz;
            evictUnpinnedLocked(0);
            bakeCount.fetch_add(1, std::memory_order_relaxed);
        }
        building.erase(buildIt);
        guard.armed = false;
        cv.notify_all();
        return ok ? lut : nullptr;
    }

    void clear()
    {
        std::lock_guard<std::mutex> lock(mtx);
        lru.clear();
        map.clear();
        totalBytes = 0;
    }
};

LUTCache &lutCache()
{
    static LUTCache cache;
    return cache;
}

// ============================================================================
// Content-SHA-keyed caches for manifest, spectral standards, & stock files
// ============================================================================
struct ParsedManifest {
    Glib::ustring canonicalRoot;
    std::string standardsFile;
    std::string standardsSha256;
    std::vector<PrintStockCatalogEntry> stocks;
};

struct ManifestCache {
    std::mutex mtx;
    bool loaded = false;
    std::string canonicalPath;
    std::string sha256;
    ParsedManifest data;
};

ManifestCache &manifestCache()
{
    static ManifestCache c;
    return c;
}

struct SpectralStandardsCache {
    std::mutex mtx;
    bool loaded = false;
    std::string canonicalPath;
    std::string pinnedSha256;
    SpectralStandards data;
};

SpectralStandardsCache &spectralCache()
{
    static SpectralStandardsCache c;
    return c;
}

struct ValidatedStockCache {
    static constexpr size_t MAX_ENTRIES = 64u;

    struct Entry {
        std::string cacheKey; // canonicalPath + "|" + sha256
        PrintStock stock;
    };

    std::mutex mtx;
    std::list<Entry> lru; // front = MRU, back = LRU
    std::unordered_map<std::string, std::list<Entry>::iterator> map;

    bool get(const std::string &cacheKey, PrintStock &outStock)
    {
        std::lock_guard<std::mutex> lock(mtx);
        auto it = map.find(cacheKey);
        if (it == map.end()) {
            return false;
        }
        lru.splice(lru.begin(), lru, it->second);
        outStock = it->second->stock;
        return true;
    }

    void put(const std::string &cacheKey, const PrintStock &stock)
    {
        std::lock_guard<std::mutex> lock(mtx);
        auto it = map.find(cacheKey);
        if (it != map.end()) {
            it->second->stock = stock;
            lru.splice(lru.begin(), lru, it->second);
            return;
        }
        Entry e;
        e.cacheKey = cacheKey;
        e.stock = stock;
        lru.push_front(std::move(e));
        const auto nodeIt = lru.begin();
        try {
            map.emplace(nodeIt->cacheKey, nodeIt);
        } catch (...) {
            lru.erase(nodeIt);
            throw;
        }
        while (lru.size() > MAX_ENTRIES) {
            const auto backIt = std::prev(lru.end());
            map.erase(backIt->cacheKey);
            lru.erase(backIt);
        }
    }

    void clear()
    {
        std::lock_guard<std::mutex> lock(mtx);
        lru.clear();
        map.clear();
    }
};

ValidatedStockCache &stockCache()
{
    static ValidatedStockCache c;
    return c;
}

// ============================================================================
// Exact Section 4.1 AgX Neutral ART v1 constants
// ============================================================================
struct AgxConstants {
    double I[3][3];
    double O[3][3];
    double p;
    double q;
    double s;
    double m;
    double kLow;
    double kHigh;
    double minVal;
    double maxVal;

    AgxConstants()
    {
        const double rawI[3][3] = {
            {0.856627153315983, 0.095121240538159, 0.048251606145858},
            {0.137318972929847, 0.761241990602591, 0.101439036467562},
            {0.111898212999950, 0.076799418603190, 0.811302368396859}};
        const double rawO[3][3] = {
            { 1.127100581814437, -0.110606643096603, -0.016493938717835},
            {-0.141329763498438,  1.157823702216272, -0.016493938717834},
            {-0.141329763498438, -0.110606643096603,  1.251936406595041}};
        for (int r = 0; r < 3; ++r) {
            const double sumI = rawI[r][0] + rawI[r][1] + rawI[r][2];
            const double sumO = rawO[r][0] + rawO[r][1] + rawO[r][2];
            for (int c = 0; c < 3; ++c) {
                I[r][c] = rawI[r][c] / sumI;
                O[r][c] = rawO[r][c] / sumO;
            }
        }
        p = 10.0 / 16.5;
        q = std::pow(0.18, 1.0 / 2.4);
        s = 2.4;
        m = 1.5;
        kLow = std::pow(std::pow(q, -m) - std::pow(s * p, -m), -1.0 / m);
        kHigh = std::pow(
            std::pow(1.0 - q, -m) - std::pow(s * (1.0 - p), -m), -1.0 / m);
        minVal = 0.18 * std::exp2(-10.0);
        maxVal = 0.18 * std::exp2(6.5);
    }
};

const AgxConstants &agxConst()
{
    static const AgxConstants c;
    return c;
}

bool destBlackPointIsZeroPP(cmsHPROFILE prof, int intent)
{
    static std::mutex mtx;
    static std::map<std::pair<cmsHPROFILE, int>, bool> cache;
    std::lock_guard<std::mutex> lock(mtx);
    const auto key = std::make_pair(prof, intent);
    auto it = cache.find(key);
    if (it != cache.end()) {
        return it->second;
    }
    constexpr double eps = 1e-6;
    cmsCIEXYZ bp;
    const bool ret = !cmsDetectDestinationBlackPoint(&bp, prof, intent, 0) ||
                     (std::fabs(bp.X) < eps && std::fabs(bp.Y) < eps &&
                      std::fabs(bp.Z) < eps);
    cache[key] = ret;
    return ret;
}

} // namespace

// ============================================================================
// PrintStockPchip (Section 2.3)
// ============================================================================
bool PrintStockPchip::build(const std::vector<double> &hKnots,
                            const std::vector<double> &dKnots, std::string &err)
{
    const size_t n = hKnots.size();
    if (n < 2 || n > 4096 || dKnots.size() != n) {
        err = "curve must have 2..4096 knots";
        return false;
    }
    for (size_t i = 0; i < n; ++i) {
        if (!std::isfinite(hKnots[i]) || hKnots[i] < -30.0 ||
            hKnots[i] > 30.0) {
            err = "knot h out of [-30, 30]";
            return false;
        }
        if (!std::isfinite(dKnots[i]) || dKnots[i] < 0.0 || dKnots[i] > 12.0) {
            err = "knot D out of [0, 12]";
            return false;
        }
    }
    for (size_t i = 0; i + 1 < n; ++i) {
        if (!(hKnots[i + 1] - hKnots[i] >= 1e-6)) {
            err = "knot h must be strictly increasing with spacing >= 1e-6";
            return false;
        }
        if (dKnots[i + 1] < dKnots[i]) {
            err = "knot D must be nondecreasing";
            return false;
        }
    }
    dMin = dKnots.front();
    dMax = dKnots.back();
    deltaD = dMax - dMin;
    if (!(deltaD >= 1e-5)) {
        err = "curve deltaD must be >= 1e-5";
        return false;
    }

    h = hKnots;
    D = dKnots;
    d.resize(n - 1);
    std::vector<double> s(n - 1);
    for (size_t i = 0; i + 1 < n; ++i) {
        d[i] = h[i + 1] - h[i];
        s[i] = (D[i + 1] - D[i]) / d[i];
    }
    m.assign(n, 0.0);
    // m[0] = 0 and m[n-1] = 0 for C1 flat tails (including n == 2)
    for (size_t i = 1; i + 1 < n; ++i) {
        if (s[i - 1] <= 0.0 || s[i] <= 0.0) {
            m[i] = 0.0;
        } else {
            const double w1 = 2.0 * d[i] + d[i - 1];
            const double w2 = d[i] + 2.0 * d[i - 1];
            m[i] = (w1 + w2) / (w1 / s[i - 1] + w2 / s[i]);
        }
    }
    return true;
}

double PrintStockPchip::evalD(double hVal, bool &lowHit, bool &highHit) const
{
    lowHit = false;
    highHit = false;
    if (hVal <= h.front()) {
        lowHit = true;
        return D.front();
    }
    if (hVal >= h.back()) {
        highHit = true;
        return D.back();
    }
    auto it = std::upper_bound(h.begin(), h.end(), hVal);
    size_t i = static_cast<size_t>(it - h.begin());
    if (i > 0) {
        --i;
    }
    if (i + 1 >= h.size()) {
        i = h.size() - 2;
    }
    const double di = d[i];
    const double t = (hVal - h[i]) / di;
    const double t2 = t * t;
    const double t3 = t2 * t;
    double val = (2.0 * t3 - 3.0 * t2 + 1.0) * D[i] +
                 (t3 - 2.0 * t2 + t) * di * m[i] +
                 (-2.0 * t3 + 3.0 * t2) * D[i + 1] +
                 (t3 - t2) * di * m[i + 1];
    // Clamp rounding to neighboring knot values
    if (val < D[i]) {
        val = D[i];
    } else if (val > D[i + 1]) {
        val = D[i + 1];
    }
    return val;
}

double PrintStockPchip::evalNorm(double hVal, bool &lowHit, bool &highHit) const
{
    const double dVal = evalD(hVal, lowHit, highHit);
    const double n = (dVal - dMin) / deltaD;
    return n <= 0.0 ? 0.0 : (n >= 1.0 ? 1.0 : n);
}

// ============================================================================
// PrintStock helpers
// ============================================================================
const char *PrintStock::modelTypeString() const
{
    switch (modelType) {
    case ModelType::Primaries:
        return "primaries";
    case ModelType::Transmission:
        return "transmission";
    case ModelType::Reflection:
        return "reflection";
    case ModelType::KM:
        return "km";
    }
    return "primaries";
}

const char *PrintStock::mediumString() const
{
    return medium == Medium::Film ? "film" : "paper";
}

// ============================================================================
// PrintLUT3D tetrahedral interpolation (Section 3.3)
// ============================================================================
void PrintLUT3D::evalTetra(double n0, double n1, double n2,
                           double outXYZ[3]) const
{
    const int N = gridSize;
    const int S = N - 1;
    const double p0 = std::max(0.0, std::min(1.0, n0)) * S;
    const double p1 = std::max(0.0, std::min(1.0, n1)) * S;
    const double p2 = std::max(0.0, std::min(1.0, n2)) * S;

    const int i0 = std::min(static_cast<int>(std::floor(p0)), S - 1);
    const int i1 = std::min(static_cast<int>(std::floor(p1)), S - 1);
    const int i2 = std::min(static_cast<int>(std::floor(p2)), S - 1);

    const double f0 = p0 - i0;
    const double f1 = p1 - i1;
    const double f2 = p2 - i2;

    const size_t st0 = size_t(N) * N * 3;
    const size_t st1 = size_t(N) * 3;
    const size_t st2 = 3;
    const size_t base = i0 * st0 + i1 * st1 + i2 * st2;

    double fa, fb, fc;
    size_t sA, sB, sC;

    // Fixed RGB tie order: f0 >= f1 >= f2 etc.
    if (f0 >= f1) {
        if (f1 >= f2) {
            fa = f0; fb = f1; fc = f2;
            sA = st0; sB = st1; sC = st2;
        } else if (f0 >= f2) {
            fa = f0; fb = f2; fc = f1;
            sA = st0; sB = st2; sC = st1;
        } else {
            fa = f2; fb = f0; fc = f1;
            sA = st2; sB = st0; sC = st1;
        }
    } else {
        if (f0 >= f2) {
            fa = f1; fb = f0; fc = f2;
            sA = st1; sB = st0; sC = st2;
        } else if (f1 >= f2) {
            fa = f1; fb = f2; fc = f0;
            sA = st1; sB = st2; sC = st0;
        } else {
            fa = f2; fb = f1; fc = f0;
            sA = st2; sB = st1; sC = st0;
        }
    }

    const size_t v0 = base;
    const size_t v1 = v0 + sA;
    const size_t v2 = v1 + sB;
    const size_t v3 = v2 + sC;

    const double w0 = 1.0 - fa;
    const double w1 = fa - fb;
    const double w2 = fb - fc;
    const double w3 = fc;

    const float *d = data.data();
    outXYZ[0] = w0 * d[v0 + 0] + w1 * d[v1 + 0] + w2 * d[v2 + 0] + w3 * d[v3 + 0];
    outXYZ[1] = w0 * d[v0 + 1] + w1 * d[v1 + 1] + w2 * d[v2 + 1] + w3 * d[v3 + 1];
    outXYZ[2] = w0 * d[v0 + 2] + w1 * d[v1 + 2] + w2 * d[v2 + 2] + w3 * d[v3 + 2];
}

// ============================================================================
// Effective-params resolver (Section 1.2)
// ============================================================================
void resolveEffectiveProcParams(const procparams::ProcParams &requested,
                                procparams::ProcParams &effective,
                                std::vector<std::string> *suppressedOut)
{
    effective = requested;
    if (suppressedOut) {
        suppressedOut->clear();
    }
    if (!requested.printProjection.enabled) {
        return;
    }
    if (requested.toneCurve.enabled || requested.toneCurve.histmatching) {
        if (suppressedOut) {
            suppressedOut->push_back("ToneCurve");
        }
    }
    if (requested.logenc.enabled || requested.logenc.autocompute) {
        if (suppressedOut) {
            suppressedOut->push_back("Log Tone Mapping");
        }
    }
    if (requested.filmSimulation.enabled) {
        if (suppressedOut) {
            suppressedOut->push_back("FilmSimulation");
        }
    }
    effective.toneCurve.enabled = false;
    effective.toneCurve.histmatching = false;
    effective.logenc.enabled = false;
    effective.logenc.autocompute = false;
    effective.filmSimulation.enabled = false;
}

// ============================================================================
// Asset directory, access boundary, strict manifest & spectral standards
// ============================================================================
ScopedPrintStockAccessPolicy::ScopedPrintStockAccessPolicy(
    const PrintStockAccessPolicy &policy)
    : policy_(policy), prev_(tlsPrintStockAccessPolicy)
{
    tlsPrintStockAccessPolicy = &policy_;
}

ScopedPrintStockAccessPolicy::~ScopedPrintStockAccessPolicy()
{
    tlsPrintStockAccessPolicy = prev_;
}

const PrintStockAccessPolicy *ScopedPrintStockAccessPolicy::current()
{
    return tlsPrintStockAccessPolicy;
}

bool checkPrintStockAccessPath(
    const Glib::ustring &path, const PrintStockAccessPolicy &accessPolicy,
    Glib::ustring &canonicalOut, PrintProjectionError &err)
{
    err.clear();
    canonicalOut.clear();

    Glib::ustring canonFile;
    if (!canonicalizeRegularFilePath(path, canonFile, err)) {
        return false;
    }
    if (!checkCanonicalPathAgainstPolicy(canonFile, &accessPolicy, path.raw(),
                                         err)) {
        return false;
    }
    canonicalOut = canonFile;
    return true;
}

Glib::ustring getPrintStocksDir()
{
    // 1. Explicit environment override (authoritative when set)
    if (const char *env = std::getenv("ART_PRINT_STOCKS_DIR")) {
        if (*env) {
            return Glib::ustring(env);
        }
    }

    auto tryDir = [](const Glib::ustring &cand) -> bool {
        Glib::ustring canon;
        return canonicalizeDirectoryPath(cand, canon);
    };

    // 2. options.ART_base_dir
    if (!art::gui::options.ART_base_dir.empty()) {
        Glib::ustring d1 =
            Glib::build_filename(art::gui::options.ART_base_dir, "print_stocks");
        if (tryDir(d1)) {
            return d1;
        }
        Glib::ustring d2 = Glib::build_filename(art::gui::options.ART_base_dir,
                                                "data", "print_stocks");
        if (tryDir(d2)) {
            return d2;
        }
    }

    // 3. Executable-relative directories (never process CWD)
    const Glib::ustring exeDir = art::utils::getExecutablePath("");
    if (!exeDir.empty()) {
        Glib::ustring e1 = Glib::build_filename(exeDir, "print_stocks");
        if (tryDir(e1)) {
            return e1;
        }
        Glib::ustring e2 = Glib::build_filename(exeDir, "data", "print_stocks");
        if (tryDir(e2)) {
            return e2;
        }
        Glib::ustring e3 = Glib::build_filename(exeDir, "..", "share", "ART",
                                                "print_stocks");
        if (tryDir(e3)) {
            return e3;
        }
    }

    // 4. Compile-time absolute DATADIR (never relative ".")
#ifdef DATA_SEARCH_PATH
    if (Glib::path_is_absolute(DATA_SEARCH_PATH)) {
        Glib::ustring dd =
            Glib::build_filename(DATA_SEARCH_PATH, "print_stocks");
        if (tryDir(dd)) {
            return dd;
        }
    }
#endif

    // Deterministic non-CWD fallback for error reporting
    if (!art::gui::options.ART_base_dir.empty()) {
        return Glib::build_filename(art::gui::options.ART_base_dir,
                                    "print_stocks");
    }
    if (!exeDir.empty()) {
        return Glib::build_filename(exeDir, "print_stocks");
    }
    return "";
}

namespace {

bool loadStrictManifest(ParsedManifest &out, PrintProjectionError &err)
{
    err.clear();
    const Glib::ustring dir = getPrintStocksDir();
    Glib::ustring canonRoot;
    if (dir.empty() || !canonicalizeDirectoryPath(dir, canonRoot)) {
        err.set("stock_missing",
                "built-in print stocks directory not found: " + dir.raw());
        return false;
    }

    const Glib::ustring manifestJoin =
        Glib::build_filename(canonRoot, "manifest.json");
    PrintStockAccessPolicy rootPolicy;
    rootPolicy.enforced = true;
    rootPolicy.roots.push_back(canonRoot);

    std::string raw;
    Glib::ustring canonManifest;
    if (!openAndReadAuthorizedLocalFile(manifestJoin, &rootPolicy,
                                        4u * 1024u * 1024u, raw, canonManifest,
                                        err)) {
        return false;
    }
    const std::string manifestSha = sha256Hex(raw.data(), raw.size());

    {
        std::lock_guard<std::mutex> lock(manifestCache().mtx);
        if (manifestCache().loaded &&
            manifestCache().canonicalPath == canonManifest.raw() &&
            manifestCache().sha256 == manifestSha &&
            manifestCache().data.canonicalRoot == canonRoot) {
            out = manifestCache().data;
            return true;
        }
    }
    std::string synErr;
    if (!checkJsonNestingAndSyntaxPrecheck(raw, 12, false, synErr)) {
        err.set("stock_invalid", "manifest.json: " + synErr);
        return false;
    }
    const char *endPtr = nullptr;
    cJSON *root = cJSON_ParseWithOpts(raw.c_str(), &endPtr, 1);
    if (!root) {
        err.set("stock_invalid", "manifest.json: JSON parse failed");
        return false;
    }
    std::unique_ptr<cJSON, decltype(&cJSON_Delete)> guard(root, cJSON_Delete);

    if (!checkNoDuplicateKeysAndDepth(root, 0, 12, "manifest", synErr)) {
        err.set("stock_invalid", "manifest.json: " + synErr);
        return false;
    }

    const cJSON *schema = cJSON_GetObjectItemCaseSensitive(root, "schema");
    const cJSON *ver = cJSON_GetObjectItemCaseSensitive(root, "version");
    if (!cJSON_IsString(schema) || !schema->valuestring ||
        std::string(schema->valuestring) != "art.print-stock-manifest" ||
        !cJSON_IsNumber(ver) || ver->valuedouble != 1.0) {
        err.set("stock_invalid",
                "manifest.json: unsupported schema or version");
        return false;
    }

    const cJSON *specStd =
        cJSON_GetObjectItemCaseSensitive(root, "spectral_standards");
    if (!cJSON_IsObject(specStd)) {
        err.set("stock_invalid",
                "manifest.json: missing required spectral_standards object");
        return false;
    }
    ParsedManifest parsed;
    parsed.canonicalRoot = canonRoot;
    if (!readValidString(specStd, "file", "manifest.spectral_standards",
                         parsed.standardsFile, synErr)) {
        err.set("stock_invalid", "manifest.json: " + synErr);
        return false;
    }
    std::string relErr;
    if (!isManifestRelativeFilename(parsed.standardsFile, relErr)) {
        err.set("stock_invalid",
                "manifest.json: spectral_standards.file: " + relErr);
        return false;
    }
    if (!readValidString(specStd, "sha256", "manifest.spectral_standards",
                         parsed.standardsSha256, synErr) ||
        !isValidSha256Hex(parsed.standardsSha256)) {
        err.set("stock_invalid",
                "manifest.json: spectral_standards.sha256 must be 64 lowercase "
                "hex characters");
        return false;
    }

    const cJSON *stocks = cJSON_GetObjectItemCaseSensitive(root, "stocks");
    if (!cJSON_IsArray(stocks)) {
        err.set("stock_invalid", "manifest.json: missing stocks array");
        return false;
    }

    std::unordered_set<std::string> seenIds;
    int idx = 0;
    for (const cJSON *item = stocks->child; item; item = item->next, ++idx) {
        const std::string itemPath =
            "manifest.stocks[" + std::to_string(idx) + "]";
        if (!cJSON_IsObject(item)) {
            err.set("stock_invalid", itemPath + ": expected object");
            return false;
        }
        auto getOptStr = [&](const char *k) -> std::string {
            const cJSON *v = cJSON_GetObjectItemCaseSensitive(item, k);
            return (v && cJSON_IsString(v) && v->valuestring) ? v->valuestring
                                                              : "";
        };
        PrintStockCatalogEntry e;
        if (!readValidString(item, "id", itemPath, e.id, synErr) ||
            !isValidId(e.id)) {
            err.set("stock_invalid",
                    itemPath + ".id: must match ^[a-z0-9_]{1,64}$");
            return false;
        }
        if (e.id == "agx_neutral_v1" || !seenIds.insert(e.id).second) {
            err.set("stock_invalid",
                    itemPath + ".id: duplicate or reserved stock id \"" + e.id +
                        "\"");
            return false;
        }
        synErr.clear();
        relErr.clear();
        if (!readValidString(item, "file", itemPath, e.file, synErr)) {
            err.set("stock_invalid", "manifest.json: " + synErr);
            return false;
        }
        if (!isManifestRelativeFilename(e.file, relErr)) {
            err.set("stock_invalid", itemPath + ".file: " + relErr);
            return false;
        }
        synErr.clear();
        if (!readValidString(item, "sha256", itemPath, e.sha256, synErr) ||
            !isValidSha256Hex(e.sha256)) {
            err.set("stock_invalid",
                    itemPath +
                        ".sha256: must be 64 lowercase hex characters");
            return false;
        }
        e.name = getOptStr("name");
        e.medium = getOptStr("medium");
        e.modelType = getOptStr("model_type");
        e.defaultView = getOptStr("default_view");
        e.method = getOptStr("method");
        e.license = getOptStr("license");
        e.attribution = getOptStr("attribution");
        const cJSON *approx =
            cJSON_GetObjectItemCaseSensitive(item, "approximation");
        if (approx) {
            if (!cJSON_IsBool(approx)) {
                err.set("stock_invalid",
                        itemPath + ".approximation: expected boolean");
                return false;
            }
            e.approximation = cJSON_IsTrue(approx);
        }
        const cJSON *views =
            cJSON_GetObjectItemCaseSensitive(item, "allowed_views");
        if (cJSON_IsArray(views)) {
            for (const cJSON *v = views->child; v; v = v->next) {
                if (cJSON_IsString(v) && v->valuestring) {
                    e.allowedViews.emplace_back(v->valuestring);
                }
            }
        }
        parsed.stocks.push_back(std::move(e));
    }

    {
        std::lock_guard<std::mutex> lock(manifestCache().mtx);
        manifestCache().loaded = true;
        manifestCache().canonicalPath = canonManifest.raw();
        manifestCache().sha256 = manifestSha;
        manifestCache().data = parsed;
    }
    out = std::move(parsed);
    return true;
}

bool loadSpectralStandardsWithManifest(const ParsedManifest &manifest,
                                       SpectralStandards &out,
                                       PrintProjectionError &err)
{
    err.clear();
    const Glib::ustring joinedPath =
        Glib::build_filename(manifest.canonicalRoot, manifest.standardsFile);
    PrintStockAccessPolicy rootPolicy;
    rootPolicy.enforced = true;
    rootPolicy.roots.push_back(manifest.canonicalRoot);

    std::string raw;
    Glib::ustring canonPath;
    if (!openAndReadAuthorizedLocalFile(joinedPath, &rootPolicy,
                                        4u * 1024u * 1024u, raw, canonPath,
                                        err)) {
        return false;
    }
    const std::string actualSha = sha256Hex(raw.data(), raw.size());
    if (actualSha != manifest.standardsSha256) {
        err.set("stock_changed",
                "spectral_standards.json SHA-256 mismatch against manifest "
                "(expected " +
                    manifest.standardsSha256 + ", actual " + actualSha + ")");
        return false;
    }

    {
        std::lock_guard<std::mutex> lock(spectralCache().mtx);
        if (spectralCache().loaded &&
            spectralCache().canonicalPath == canonPath.raw() &&
            spectralCache().pinnedSha256 == manifest.standardsSha256 &&
            spectralCache().data.fileSha256 == actualSha) {
            out = spectralCache().data;
            return true;
        }
    }

    std::string synErr;
    if (!checkJsonNestingAndSyntaxPrecheck(raw, 12, false, synErr)) {
        err.set("stock_invalid", "spectral_standards.json: " + synErr);
        return false;
    }
    const char *endPtr = nullptr;
    cJSON *root = cJSON_ParseWithOpts(raw.c_str(), &endPtr, 1);
    if (!root) {
        err.set("stock_invalid", "spectral_standards.json: JSON parse failed");
        return false;
    }
    std::unique_ptr<cJSON, decltype(&cJSON_Delete)> guard(root, cJSON_Delete);

    const cJSON *schema = cJSON_GetObjectItemCaseSensitive(root, "schema");
    const cJSON *ver = cJSON_GetObjectItemCaseSensitive(root, "version");
    if (!cJSON_IsString(schema) || !schema->valuestring ||
        std::string(schema->valuestring) != "art.spectral-standards" ||
        !cJSON_IsNumber(ver) || ver->valuedouble != 1.0) {
        err.set("stock_invalid",
                "spectral_standards.json: unsupported schema/version");
        return false;
    }

    const cJSON *wl = cJSON_GetObjectItemCaseSensitive(root, "wavelengths_nm");
    std::vector<double> wlVals;
    std::string parseErr;
    if (!readDoubleArrayExact(wl, "wavelengths_nm", SpectralStandards::N,
                              wlVals, 380.0, 780.0, false, parseErr)) {
        err.set("stock_invalid", "spectral_standards.json: " + parseErr);
        return false;
    }
    for (int k = 0; k < SpectralStandards::N; ++k) {
        if (wlVals[k] != 380.0 + k) {
            err.set("stock_invalid",
                    "spectral_standards.json: wavelengths must be 380..780 nm");
            return false;
        }
    }

    SpectralStandards res;
    res.fileSha256 = actualSha;

    const cJSON *obs = cJSON_GetObjectItemCaseSensitive(root, "cie_1931_2deg");
    if (!cJSON_IsObject(obs)) {
        err.set("stock_invalid",
                "spectral_standards.json: missing cie_1931_2deg");
        return false;
    }
    std::vector<double> vx, vy, vz;
    if (!readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(obs, "x"),
                              "cie_1931_2deg.x", SpectralStandards::N, vx, 0.0,
                              10.0, false, parseErr) ||
        !readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(obs, "y"),
                              "cie_1931_2deg.y", SpectralStandards::N, vy, 0.0,
                              10.0, false, parseErr) ||
        !readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(obs, "z"),
                              "cie_1931_2deg.z", SpectralStandards::N, vz, 0.0,
                              10.0, false, parseErr)) {
        err.set("stock_invalid", "spectral_standards.json: " + parseErr);
        return false;
    }
    std::copy(vx.begin(), vx.end(), res.cieX.begin());
    std::copy(vy.begin(), vy.end(), res.cieY.begin());
    std::copy(vz.begin(), vz.end(), res.cieZ.begin());

    std::vector<double> obsBuf;
    obsBuf.reserve(SpectralStandards::N * 3);
    obsBuf.insert(obsBuf.end(), vx.begin(), vx.end());
    obsBuf.insert(obsBuf.end(), vy.begin(), vy.end());
    obsBuf.insert(obsBuf.end(), vz.begin(), vz.end());
    res.observerSha256 = sha256Doubles(obsBuf.data(), obsBuf.size());

    const cJSON *ill = cJSON_GetObjectItemCaseSensitive(root, "illuminants");
    if (!cJSON_IsObject(ill)) {
        err.set("stock_invalid",
                "spectral_standards.json: missing illuminants");
        return false;
    }
    std::vector<double> vd50, vd65, vxen;
    if (!readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(ill, "d50"),
                              "illuminants.d50", SpectralStandards::N, vd50,
                              0.0, 1e6, false, parseErr) ||
        !readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(ill, "d65"),
                              "illuminants.d65", SpectralStandards::N, vd65,
                              0.0, 1e6, false, parseErr) ||
        !readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(ill, "xenon"),
                              "illuminants.xenon", SpectralStandards::N, vxen,
                              0.0, 1e6, false, parseErr)) {
        err.set("stock_invalid", "spectral_standards.json: " + parseErr);
        return false;
    }
    std::copy(vd50.begin(), vd50.end(), res.d50.begin());
    std::copy(vd65.begin(), vd65.end(), res.d65.begin());
    std::copy(vxen.begin(), vxen.end(), res.xenon.begin());
    res.d50Sha256 = sha256Doubles(res.d50.data(), SpectralStandards::N);
    res.d65Sha256 = sha256Doubles(res.d65.data(), SpectralStandards::N);
    res.xenonSha256 = sha256Doubles(res.xenon.data(), SpectralStandards::N);

    {
        std::lock_guard<std::mutex> lock(spectralCache().mtx);
        spectralCache().loaded = true;
        spectralCache().canonicalPath = canonPath.raw();
        spectralCache().pinnedSha256 = manifest.standardsSha256;
        spectralCache().data = res;
    }
    out = std::move(res);
    return true;
}

bool loadValidatedStockSingleHandle(const Glib::ustring &path,
                                    const PrintStockAccessPolicy *accessPolicy,
                                    PrintStock &outStock,
                                    PrintProjectionError &err)
{
    err.clear();
    std::string raw;
    Glib::ustring canonicalPath;
    if (!openAndReadAuthorizedLocalFile(path, accessPolicy,
                                        4u * 1024u * 1024u, raw, canonicalPath,
                                        err)) {
        return false;
    }
    const std::string actualSha = sha256Hex(raw.data(), raw.size());
    const std::string cacheKey = canonicalPath.raw() + "|" + actualSha;
    if (stockCache().get(cacheKey, outStock)) {
        return true;
    }
    PrintStock parsed;
    if (!validatePrintStockBytes(raw, canonicalPath.raw(), parsed, err)) {
        return false;
    }
    stockCache().put(cacheKey, parsed);
    outStock = std::move(parsed);
    return true;
}

PrintStockCatalogEntry makeAgxCatalogEntry()
{
    PrintStockCatalogEntry e;
    e.id = "agx_neutral_v1";
    e.name = "AgX Neutral (ART v1)";
    e.medium = "analytic";
    e.file = "";
    e.sha256 = "";
    e.modelType = "analytic";
    e.defaultView = "fixed";
    e.allowedViews = {"fixed"};
    e.method = "analytic";
    e.license = "GPL-3.0";
    e.attribution = "Built-in ART analytic display transform";
    e.approximation = false;
    e.available = true;
    return e;
}

} // namespace

bool loadSpectralStandards(SpectralStandards &out, PrintProjectionError &err)
{
    ParsedManifest manifest;
    if (!loadStrictManifest(manifest, err)) {
        return false;
    }
    return loadSpectralStandardsWithManifest(manifest, out, err);
}

std::vector<PrintStockCatalogEntry>
listBuiltInPrintStocks(PrintProjectionError *err)
{
    std::vector<PrintStockCatalogEntry> entries;
    entries.push_back(makeAgxCatalogEntry());

    ParsedManifest manifest;
    PrintProjectionError localErr;
    if (!loadStrictManifest(manifest, localErr)) {
        if (err) {
            *err = localErr;
        }
        return entries;
    }

    // Verify pinned spectral standards once for all spectral catalog entries
    SpectralStandards stdSpec;
    PrintProjectionError stdErr;
    const bool standardsOk =
        loadSpectralStandardsWithManifest(manifest, stdSpec, stdErr);

    PrintStockAccessPolicy rootPolicy;
    rootPolicy.enforced = true;
    rootPolicy.roots.push_back(manifest.canonicalRoot);

    for (auto e : manifest.stocks) {
        const Glib::ustring stockJoin =
            Glib::build_filename(manifest.canonicalRoot, e.file);
        std::string raw;
        Glib::ustring canonStock;
        PrintProjectionError rerr;
        if (!openAndReadAuthorizedLocalFile(stockJoin, &rootPolicy,
                                            4u * 1024u * 1024u, raw, canonStock,
                                            rerr)) {
            e.available = false;
            e.unavailableReason = rerr.full();
        } else {
            const std::string actualSha = sha256Hex(raw.data(), raw.size());
            if (actualSha != e.sha256) {
                e.available = false;
                e.unavailableReason = "sha256 mismatch against manifest";
            } else if (e.modelType != "primaries" && !standardsOk) {
                e.available = false;
                e.unavailableReason =
                    "spectral standards unavailable: " + stdErr.full();
            } else {
                e.available = true;
            }
        }
        entries.push_back(std::move(e));
    }
    return entries;
}

// ============================================================================
// Strict Section 7 JSON v1 validator
// ============================================================================
bool validatePrintStockBytes(const std::string &rawBytes,
                             const std::string &sourceLabel,
                             PrintStock &outStock, PrintProjectionError &err)
{
    err.clear();
    if (rawBytes.size() > 4u * 1024u * 1024u) {
        err.set("stock_invalid", "stock JSON exceeds 4 MiB limit");
        return false;
    }
    std::string synErr;
    if (!checkJsonNestingAndSyntaxPrecheck(rawBytes, 12, true, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    const char *endPtr = nullptr;
    cJSON *root = cJSON_ParseWithOpts(rawBytes.c_str(), &endPtr, 1);
    if (!root) {
        err.set("stock_invalid", "JSON parse failed");
        return false;
    }
    std::unique_ptr<cJSON, decltype(&cJSON_Delete)> guard(root, cJSON_Delete);

    if (!checkNoDuplicateKeysAndDepth(root, 0, 12, "", synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }

    const std::set<std::string> rootReq = {
        "schema",     "version",  "id",     "name",  "medium",
        "provenance", "coupling", "curves", "model", "viewing"};
    if (!checkObjectKeys(root, "root", rootReq, {}, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }

    PrintStock st;
    st.sha256 = sha256Hex(rawBytes.data(), rawBytes.size());
    st.sourcePath = sourceLabel;

    std::string schemaStr;
    if (!readValidString(root, "schema", "root", schemaStr, synErr) ||
        schemaStr != "art.print-stock") {
        err.set("stock_invalid",
                "root.schema: expected \"art.print-stock\"");
        return false;
    }
    {
        double ver = 0.0;
        if (!readFiniteDouble(cJSON_GetObjectItemCaseSensitive(root, "version"),
                              "root.version", ver, synErr) ||
            ver != 1.0) {
            err.set("stock_invalid", "root.version: expected 1");
            return false;
        }
    }
    if (!readValidString(root, "id", "root", st.id, synErr) ||
        !isValidId(st.id)) {
        err.set("stock_invalid",
                "root.id: must match ^[a-z0-9_]{1,64}$");
        return false;
    }
    if (!readValidString(root, "name", "root", st.name, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    {
        std::string med;
        if (!readValidString(root, "medium", "root", med, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        if (med == "film") {
            st.medium = PrintStock::Medium::Film;
        } else if (med == "paper") {
            st.medium = PrintStock::Medium::Paper;
        } else {
            err.set("stock_invalid",
                    "root.medium: expected \"film\" or \"paper\"");
            return false;
        }
    }

    // Provenance
    const cJSON *prov = cJSON_GetObjectItemCaseSensitive(root, "provenance");
    const std::set<std::string> provReq = {
        "author", "source",   "revision", "license",
        "process", "geometry", "method",  "notes"};
    if (!checkObjectKeys(prov, "provenance", provReq, {}, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    if (!readValidString(prov, "author", "provenance", st.provenance.author,
                         synErr) ||
        !readValidString(prov, "source", "provenance", st.provenance.source,
                         synErr) ||
        !readValidString(prov, "revision", "provenance", st.provenance.revision,
                         synErr) ||
        !readValidString(prov, "license", "provenance", st.provenance.license,
                         synErr) ||
        !readValidString(prov, "process", "provenance", st.provenance.process,
                         synErr) ||
        !readValidString(prov, "geometry", "provenance", st.provenance.geometry,
                         synErr) ||
        !readValidString(prov, "method", "provenance", st.provenance.method,
                         synErr) ||
        !readValidString(prov, "notes", "provenance", st.provenance.notes,
                         synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    if (st.provenance.method != "measured" &&
        st.provenance.method != "derived" &&
        st.provenance.method != "creative") {
        err.set("stock_invalid",
                "provenance.method: expected measured, derived, or creative");
        return false;
    }

    // Curves (parse before coupling so we can check grayLogH strictly inside range)
    const cJSON *curves = cJSON_GetObjectItemCaseSensitive(root, "curves");
    if (!cJSON_IsArray(curves) || cJSON_GetArraySize(curves) != 3) {
        err.set("stock_invalid", "curves: expected array of 3 Curve objects");
        return false;
    }
    int cIdx = 0;
    for (const cJSON *cObj = curves->child; cObj; cObj = cObj->next, ++cIdx) {
        const std::string cPath = "curves[" + std::to_string(cIdx) + "]";
        if (!checkObjectKeys(cObj, cPath, {"knots"}, {}, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        const cJSON *knots = cJSON_GetObjectItemCaseSensitive(cObj, "knots");
        if (!cJSON_IsArray(knots)) {
            err.set("stock_invalid", cPath + ".knots: expected array");
            return false;
        }
        const int kn = cJSON_GetArraySize(knots);
        if (kn < 2 || kn > 4096) {
            err.set("stock_invalid",
                    cPath + ".knots: expected 2..4096 pairs");
            return false;
        }
        std::vector<double> hk(kn), dk(kn);
        int k = 0;
        for (const cJSON *pair = knots->child; pair; pair = pair->next, ++k) {
            if (!cJSON_IsArray(pair) || cJSON_GetArraySize(pair) != 2) {
                err.set("stock_invalid", cPath + ".knots[" + std::to_string(k) +
                                             "]: expected [h, D] pair");
                return false;
            }
            if (!readFiniteDouble(pair->child,
                                  cPath + ".knots[" + std::to_string(k) + "][0]",
                                  hk[k], synErr) ||
                !readFiniteDouble(pair->child->next,
                                  cPath + ".knots[" + std::to_string(k) + "][1]",
                                  dk[k], synErr)) {
                err.set("stock_invalid", synErr);
                return false;
            }
        }
        if (!st.curves[cIdx].build(hk, dk, synErr)) {
            err.set("stock_invalid", cPath + ": " + synErr);
            return false;
        }
    }

    // Coupling
    const cJSON *coup = cJSON_GetObjectItemCaseSensitive(root, "coupling");
    const std::set<std::string> coupReq = {"sceneMatrix", "beta", "layerMix",
                                           "grayLogH", "flashRatio"};
    if (!checkObjectKeys(coup, "coupling", coupReq, {}, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    if (!readMat3(cJSON_GetObjectItemCaseSensitive(coup, "sceneMatrix"),
                  "coupling.sceneMatrix", st.sceneMatrix, -8.0, 8.0, true,
                  synErr) ||
        !readVec3(cJSON_GetObjectItemCaseSensitive(coup, "beta"),
                  "coupling.beta", st.beta, 0.05, 3.0, synErr) ||
        !readMat3(cJSON_GetObjectItemCaseSensitive(coup, "layerMix"),
                  "coupling.layerMix", st.layerMix, 0.0, 1.0, true, synErr) ||
        !readVec3(cJSON_GetObjectItemCaseSensitive(coup, "grayLogH"),
                  "coupling.grayLogH", st.grayLogH, -30.0, 30.0, synErr) ||
        !readVec3(cJSON_GetObjectItemCaseSensitive(coup, "flashRatio"),
                  "coupling.flashRatio", st.flashRatio, 0.0, 8.0, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    if (std::fabs(st.flashRatio[1] - 1.0) > 1e-6) {
        err.set("stock_invalid",
                "coupling.flashRatio[1] (green) must equal 1");
        return false;
    }
    st.flashRatio[1] = 1.0;

    for (int c = 0; c < 3; ++c) {
        if (!(st.grayLogH[c] > st.curves[c].h.front() &&
              st.grayLogH[c] < st.curves[c].h.back())) {
            err.set("stock_invalid",
                    "coupling.grayLogH[" + std::to_string(c) +
                        "]: must lie strictly inside curve h range");
            return false;
        }
    }
    // Exact identity check only after row normalization (P2 #13):
    // never drop small positive off-diagonal mixing coefficients!
    st.layerMixIsIdentity = true;
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            const double target = (i == j) ? 1.0 : 0.0;
            if (st.layerMix[i][j] != target) {
                st.layerMixIsIdentity = false;
            }
        }
    }

    // Model
    const cJSON *model = cJSON_GetObjectItemCaseSensitive(root, "model");
    if (!cJSON_IsObject(model)) {
        err.set("stock_invalid", "model: expected object");
        return false;
    }
    std::string mtype;
    if (!readValidString(model, "type", "model", mtype, synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    auto parseGrid = [&](const cJSON *mObj) -> bool {
        double g = 0.0;
        if (!readFiniteDouble(cJSON_GetObjectItemCaseSensitive(mObj, "grid"),
                              "model.grid", g, synErr) ||
            (g != 65.0 && g != 129.0)) {
            err.set("stock_invalid", "model.grid: expected 65 or 129");
            return false;
        }
        st.gridSize = static_cast<int>(g);
        return true;
    };

    if (mtype == "primaries") {
        if (!checkObjectKeys(model, "model", {"type", "xy", "white"}, {},
                             synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        st.modelType = PrintStock::ModelType::Primaries;
        const cJSON *xy = cJSON_GetObjectItemCaseSensitive(model, "xy");
        if (!cJSON_IsArray(xy) || cJSON_GetArraySize(xy) != 3) {
            err.set("stock_invalid", "model.xy: expected 3 [x,y] pairs");
            return false;
        }
        int p = 0;
        for (const cJSON *pr = xy->child; pr; pr = pr->next, ++p) {
            if (!cJSON_IsArray(pr) || cJSON_GetArraySize(pr) != 2) {
                err.set("stock_invalid", "model.xy: expected [x,y] pair");
                return false;
            }
            if (!readFiniteDouble(pr->child, "model.xy", st.primariesXY[p][0],
                                  synErr) ||
                !readFiniteDouble(pr->child->next, "model.xy",
                                  st.primariesXY[p][1], synErr)) {
                err.set("stock_invalid", synErr);
                return false;
            }
            const double px = st.primariesXY[p][0];
            const double py = st.primariesXY[p][1];
            if (px < 0.0 || py <= 1e-6 || px + py > 1.0) {
                err.set("stock_invalid",
                        "model.xy: primary chromaticity out of valid domain");
                return false;
            }
        }
        const cJSON *wh = cJSON_GetObjectItemCaseSensitive(model, "white");
        if (!cJSON_IsArray(wh) || cJSON_GetArraySize(wh) != 2 ||
            !readFiniteDouble(wh->child, "model.white", st.whiteXY[0],
                              synErr) ||
            !readFiniteDouble(wh->child->next, "model.white", st.whiteXY[1],
                              synErr)) {
            err.set("stock_invalid", "model.white: expected [x,y] pair");
            return false;
        }
        if (st.whiteXY[0] < 0.0 || st.whiteXY[1] <= 1e-6 ||
            st.whiteXY[0] + st.whiteXY[1] > 1.0) {
            err.set("stock_invalid",
                    "model.white: chromaticity out of valid domain");
            return false;
        }
        // Build C, check condition number < 1e5, positive primary weights, Bradford CAT
        double C[3][3];
        for (int i = 0; i < 3; ++i) {
            const double x = st.primariesXY[i][0];
            const double y = st.primariesXY[i][1];
            C[0][i] = x / y;
            C[1][i] = 1.0;
            C[2][i] = (1.0 - x - y) / y;
        }
        if (!(mat3Cond2(C) < 1e5)) {
            err.set("stock_invalid",
                    "model.xy: primary matrix condition number >= 1e5");
            return false;
        }
        double Cinv[3][3];
        if (!mat3Inv(C, Cinv)) {
            err.set("stock_invalid", "model.xy: singular primary matrix");
            return false;
        }
        const double W[3] = {
            st.whiteXY[0] / st.whiteXY[1], 1.0,
            (1.0 - st.whiteXY[0] - st.whiteXY[1]) / st.whiteXY[1]};
        double S[3];
        mat3Vec(Cinv, W, S);
        for (int i = 0; i < 3; ++i) {
            if (!std::isfinite(S[i]) || S[i] <= 0.0) {
                err.set("stock_invalid",
                        "model.xy: non-positive primary weights for white");
                return false;
            }
        }
        double M[3][3];
        for (int r = 0; r < 3; ++r) {
            for (int c = 0; c < 3; ++c) {
                M[r][c] = C[r][c] * S[c];
            }
        }
        double Tcat[3][3];
        if (!computeBradfordCAT(W, PCS_D50, Tcat)) {
            err.set("stock_invalid", "model.white: invalid Bradford response");
            return false;
        }
        mat3Mul(Tcat, M, st.primariesToXYZ_D50);
        for (int r = 0; r < 3; ++r) {
            for (int c = 0; c < 3; ++c) {
                if (!std::isfinite(st.primariesToXYZ_D50[r][c])) {
                    err.set("stock_invalid",
                            "model.xy: non-finite derived primaries matrix");
                    return false;
                }
            }
        }
    } else if (mtype == "transmission") {
        if (st.medium != PrintStock::Medium::Film) {
            err.set("stock_invalid",
                    "model.type \"transmission\" requires medium \"film\"");
            return false;
        }
        if (!checkObjectKeys(model, "model", {"type", "baseD", "deltaD", "grid"},
                             {}, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        st.modelType = PrintStock::ModelType::Transmission;
        if (!readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(model, "baseD"),
                                  "model.baseD", PrintStock::SPECTRAL_N,
                                  st.baseSpec, 0.0, 12.0, false, synErr) ||
            !readSpectralA3(cJSON_GetObjectItemCaseSensitive(model, "deltaD"),
                            "model.deltaD", st.deltaD, 0.0, 12.0, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        if (!parseGrid(model)) {
            return false;
        }
    } else if (mtype == "reflection") {
        if (st.medium != PrintStock::Medium::Paper) {
            err.set("stock_invalid",
                    "model.type \"reflection\" requires medium \"paper\"");
            return false;
        }
        if (!checkObjectKeys(model, "model", {"type", "baseR", "deltaD", "grid"},
                             {}, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        st.modelType = PrintStock::ModelType::Reflection;
        if (!readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(model, "baseR"),
                                  "model.baseR", PrintStock::SPECTRAL_N,
                                  st.baseSpec, 0.0, 1.0, true, synErr) ||
            !readSpectralA3(cJSON_GetObjectItemCaseSensitive(model, "deltaD"),
                            "model.deltaD", st.deltaD, 0.0, 12.0, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        if (!parseGrid(model)) {
            return false;
        }
    } else if (mtype == "km") {
        if (st.medium != PrintStock::Medium::Paper) {
            err.set("stock_invalid",
                    "model.type \"km\" requires medium \"paper\"");
            return false;
        }
        if (!checkObjectKeys(model, "model",
                             {"type", "K0", "S0", "K", "S", "k1", "k2",
                              "specularIncluded", "grid"},
                             {}, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        st.modelType = PrintStock::ModelType::KM;
        if (!readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(model, "K0"),
                                  "model.K0", PrintStock::SPECTRAL_N, st.kmK0,
                                  0.0, 1e6, false, synErr) ||
            !readDoubleArrayExact(cJSON_GetObjectItemCaseSensitive(model, "S0"),
                                  "model.S0", PrintStock::SPECTRAL_N, st.kmS0,
                                  1e-6, 1e6, false, synErr) ||
            !readSpectralA3(cJSON_GetObjectItemCaseSensitive(model, "K"),
                            "model.K", st.kmK, 0.0, 1e6, synErr) ||
            !readSpectralA3(cJSON_GetObjectItemCaseSensitive(model, "S"),
                            "model.S", st.kmS, 0.0, 1e6, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        if (!readFiniteDouble(cJSON_GetObjectItemCaseSensitive(model, "k1"),
                              "model.k1", st.kmK1, synErr) ||
            !readFiniteDouble(cJSON_GetObjectItemCaseSensitive(model, "k2"),
                              "model.k2", st.kmK2, synErr) ||
            st.kmK1 < 0.0 || st.kmK1 > 0.99 || st.kmK2 < 0.0 ||
            st.kmK2 > 0.99) {
            err.set("stock_invalid",
                    "model.k1/k2: expected finite values in [0, 0.99]");
            return false;
        }
        const cJSON *specInc =
            cJSON_GetObjectItemCaseSensitive(model, "specularIncluded");
        if (!cJSON_IsBool(specInc)) {
            err.set("stock_invalid",
                    "model.specularIncluded: expected boolean");
            return false;
        }
        st.kmSpecularIncluded = cJSON_IsTrue(specInc);
        if (!parseGrid(model)) {
            return false;
        }
    } else {
        err.set("stock_invalid", "model.type: unsupported type \"" + mtype +
                                     "\"");
        return false;
    }

    // Viewing
    const cJSON *viewing = cJSON_GetObjectItemCaseSensitive(root, "viewing");
    if (!checkObjectKeys(viewing, "viewing", {"default", "allowed"}, {"spd"},
                         synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    if (!readValidString(viewing, "default", "viewing", st.defaultView,
                         synErr)) {
        err.set("stock_invalid", synErr);
        return false;
    }
    const cJSON *allowed = cJSON_GetObjectItemCaseSensitive(viewing, "allowed");
    if (!cJSON_IsArray(allowed) || cJSON_GetArraySize(allowed) == 0) {
        err.set("stock_invalid",
                "viewing.allowed: expected non-empty array of view tags");
        return false;
    }
    auto isTagPermitted = [&](const std::string &tag) -> bool {
        switch (st.modelType) {
        case PrintStock::ModelType::Primaries:
            return tag == "fixed";
        case PrintStock::ModelType::Transmission:
            return tag == "xenon" || tag == "embedded";
        case PrintStock::ModelType::Reflection:
        case PrintStock::ModelType::KM:
            return tag == "d50" || tag == "d65" || tag == "embedded";
        }
        return false;
    };
    std::set<std::string> seenViews;
    bool hasEmbedded = false;
    bool hasDefault = false;
    for (const cJSON *v = allowed->child; v; v = v->next) {
        if (!cJSON_IsString(v) || !v->valuestring) {
            err.set("stock_invalid",
                    "viewing.allowed: expected string entries");
            return false;
        }
        const std::string tag(v->valuestring);
        if (!isTagPermitted(tag)) {
            err.set("stock_invalid",
                    "viewing.allowed: tag \"" + tag +
                        "\" is not allowed for model \"" +
                        st.modelTypeString() + "\"");
            return false;
        }
        if (!seenViews.insert(tag).second) {
            err.set("stock_invalid",
                    "viewing.allowed: duplicate view \"" + tag + "\"");
            return false;
        }
        if (tag == "embedded") {
            hasEmbedded = true;
        }
        if (tag == st.defaultView) {
            hasDefault = true;
        }
        st.allowedViews.push_back(tag);
    }
    if (!hasDefault) {
        err.set("stock_invalid",
                "viewing.default must be present in viewing.allowed");
        return false;
    }
    const cJSON *spd = cJSON_GetObjectItemCaseSensitive(viewing, "spd");
    if (hasEmbedded) {
        if (!spd) {
            err.set("stock_invalid",
                    "viewing.spd is required when \"embedded\" is allowed");
            return false;
        }
        if (!readDoubleArrayExact(spd, "viewing.spd", PrintStock::SPECTRAL_N,
                                  st.embeddedSpd, 0.0, 1e6, false, synErr)) {
            err.set("stock_invalid", synErr);
            return false;
        }
        double peak = 0.0;
        for (double x : st.embeddedSpd) {
            if (x > peak) {
                peak = x;
            }
        }
        if (std::fabs(peak - 1.0) > 1e-6) {
            err.set("stock_invalid",
                    "viewing.spd must be peak-normalized to 1 within 1e-6");
            return false;
        }
        st.embeddedSpdSha256 =
            sha256Doubles(st.embeddedSpd.data(), PrintStock::SPECTRAL_N);
    } else if (spd) {
        err.set("stock_invalid",
                "viewing.spd must be omitted when \"embedded\" is not allowed");
        return false;
    }

    // Validate derived media white and Bradford cone response weights (> 0 and
    // finite) for EVERY allowed view at validation time (P2 #15).
    if (st.modelType != PrintStock::ModelType::Primaries) {
        SpectralStandards stdSpec;
        if (!loadSpectralStandards(stdSpec, err)) {
            return false;
        }
        for (const auto &vTag : st.allowedViews) {
            const double *L = nullptr;
            std::string spdHash;
            PrintProjectionError viewErr;
            if (!resolveViewSpd(st, stdSpec, vTag, L, spdHash, viewErr)) {
                err.set("stock_invalid",
                        "viewing.allowed[\"" + vTag + "\"]: " +
                            viewErr.message);
                return false;
            }
            double Jy0 = 0.0;
            double T_cat[3][3];
            if (!computeSpectralWhiteAndCAT(st, stdSpec, L, Jy0, T_cat,
                                            viewErr)) {
                err.set("stock_invalid",
                        "viewing.allowed[\"" + vTag + "\"]: " +
                            viewErr.message);
                return false;
            }
        }
    }

    outStock = std::move(st);
    return true;
}

bool validatePrintStockFile(
    const Glib::ustring &path, PrintStock &outStock, PrintProjectionError &err,
    const PrintStockAccessPolicy *accessPolicy)
{
    return loadValidatedStockSingleHandle(path, accessPolicy, outStock, err);
}

bool loadBuiltInPrintStock(procparams::PrintProjectionParams::Target target,
                           PrintStock &outStock, PrintProjectionError &err)
{
    err.clear();
    const char *targetId =
        procparams::PrintProjectionParams::targetToString(target);
    ParsedManifest manifest;
    if (!loadStrictManifest(manifest, err)) {
        return false;
    }
    PrintStockAccessPolicy rootPolicy;
    rootPolicy.enforced = true;
    rootPolicy.roots.push_back(manifest.canonicalRoot);

    for (const auto &e : manifest.stocks) {
        if (e.id == targetId) {
            const Glib::ustring stockJoin =
                Glib::build_filename(manifest.canonicalRoot, e.file);
            PrintStock st;
            if (!loadValidatedStockSingleHandle(stockJoin, &rootPolicy, st,
                                                err)) {
                return false;
            }
            if (st.sha256 != e.sha256) {
                err.set("stock_changed",
                        "built-in stock \"" + e.id +
                            "\" SHA-256 does not match manifest");
                return false;
            }
            if (st.id != e.id) {
                err.set("stock_invalid",
                        "built-in stock id mismatch: " + st.id + " vs " + e.id);
                return false;
            }
            if (st.modelType != PrintStock::ModelType::Primaries) {
                SpectralStandards stdSpec;
                if (!loadSpectralStandardsWithManifest(manifest, stdSpec,
                                                       err)) {
                    return false;
                }
            }
            outStock = std::move(st);
            return true;
        }
    }
    err.set("stock_missing",
            std::string("built-in stock not found in manifest: ") + targetId);
    return false;
}

std::vector<procparams::PrintProjectionParams::View>
getAllowedViewsForTarget(procparams::PrintProjectionParams::Target target)
{
    return procparams::PrintProjectionParams::allowedViewsForTarget(target);
}

bool isViewCompatibleWithTarget(
    procparams::PrintProjectionParams::Target target,
    procparams::PrintProjectionParams::View view)
{
    return procparams::PrintProjectionParams::isViewCompatibleWithTarget(target,
                                                                         view);
}

bool resolvePrintProjectionInfo(
    const procparams::PrintProjectionParams &pp,
    PrintProjectionMetrics &outInfo, PrintProjectionError &err,
    const PrintStockAccessPolicy *accessPolicy)
{
    err.clear();
    outInfo = PrintProjectionMetrics();
    if (!pp.enabled) {
        return true;
    }
    if (pp.version != 1) {
        err.set("invalid_projection",
                "unsupported Print Projection version " +
                    std::to_string(pp.version));
        return false;
    }

    if (pp.target == procparams::PrintProjectionParams::Target::AgxNeutralV1) {
        if (pp.view != procparams::PrintProjectionParams::View::Stock &&
            pp.view != procparams::PrintProjectionParams::View::Fixed) {
            err.set("unsupported_view",
                    std::string("agx_neutral_v1 only supports view \"stock\" "
                                "or \"fixed\" (got \"") +
                        procparams::PrintProjectionParams::viewToString(
                            pp.view) +
                        "\")");
            return false;
        }
        outInfo.isAgx = true;
        outInfo.effectiveDrt = "agx_neutral_v1";
        outInfo.stockSha256.clear();
        outInfo.standardsSha256.clear();
        outInfo.modelType = "analytic";
        outInfo.quality = "analytic";
        outInfo.actualView = "fixed";
        return true;
    }

    PrintStock stock;
    if (pp.target == procparams::PrintProjectionParams::Target::Custom) {
        if (pp.stockURI.empty()) {
            err.set("stock_missing",
                    "custom print projection requires StockURI");
            return false;
        }
        if (pp.stockSHA256.empty()) {
            err.set("stock_invalid",
                    "custom print projection requires pinned lowercase "
                    "StockSHA256");
            return false;
        }
        if (!validatePrintStockFile(pp.stockURI, stock, err, accessPolicy)) {
            return false;
        }
        if (stock.sha256 != pp.stockSHA256.raw()) {
            err.set("stock_changed",
                    "custom stock SHA-256 mismatch (expected " +
                        pp.stockSHA256.raw() + ", actual " + stock.sha256 +
                        ")");
            return false;
        }
    } else {
        if (!loadBuiltInPrintStock(pp.target, stock, err)) {
            return false;
        }
    }

    std::string resolvedView;
    if (pp.view == procparams::PrintProjectionParams::View::Stock) {
        resolvedView = stock.defaultView;
    } else {
        resolvedView = procparams::PrintProjectionParams::viewToString(pp.view);
        if (std::find(stock.allowedViews.begin(), stock.allowedViews.end(),
                      resolvedView) == stock.allowedViews.end()) {
            err.set("unsupported_view",
                    "view \"" + resolvedView + "\" is not allowed for stock \"" +
                        stock.id + "\"");
            return false;
        }
    }

    std::string stdSha;
    if (stock.modelType != PrintStock::ModelType::Primaries) {
        SpectralStandards stdSpec;
        if (!loadSpectralStandards(stdSpec, err)) {
            return false;
        }
        stdSha = stdSpec.fileSha256;
    }

    outInfo.isAgx = false;
    outInfo.effectiveDrt = stock.id;
    outInfo.stockSha256 = stock.sha256;
    outInfo.standardsSha256 = stdSha;
    outInfo.modelType = stock.modelTypeString();
    outInfo.quality = stock.provenance.method;
    outInfo.actualView = resolvedView;
    return true;
}

std::string computePrintProjectionAssetKey(
    const procparams::PrintProjectionParams &pp,
    const PrintStockAccessPolicy *accessPolicy)
{
    if (!pp.enabled) {
        return "off";
    }
    PrintProjectionMetrics info;
    PrintProjectionError err;
    if (!resolvePrintProjectionInfo(pp, info, err, accessPolicy)) {
        return "err|" + err.code + "|" + err.message;
    }
    if (info.isAgx) {
        return "v1|agx_neutral_v1|analytic|" + info.actualView;
    }
    return "v1|" + info.effectiveDrt + "|" + info.actualView + "|" +
           info.stockSha256 + "|" + info.standardsSha256;
}

// ============================================================================
// Direct spectral evaluation & LUT cache entry point
// ============================================================================
bool evaluateSpectralDirect(const PrintStock &stock,
                            const SpectralStandards &stdSpec,
                            const std::string &resolvedView, double n0,
                            double n1, double n2, double outXYZ_D50[3],
                            PrintProjectionError &err)
{
    const double *L = nullptr;
    std::string spdHash;
    if (!resolveViewSpd(stock, stdSpec, resolvedView, L, spdHash, err)) {
        return false;
    }
    double Jy0 = 0.0;
    double T_cat[3][3];
    if (!computeSpectralWhiteAndCAT(stock, stdSpec, L, Jy0, T_cat, err)) {
        return false;
    }

    constexpr int N = PrintStock::SPECTRAL_N;
    double J[3] = {0.0, 0.0, 0.0};
    for (int k = 0; k < N; ++k) {
        const double wk = (k == 0 || k == N - 1) ? 0.5 : 1.0;
        double Q = 0.0;
        if (stock.modelType == PrintStock::ModelType::Transmission) {
            const double D = stock.baseSpec[k] + n0 * stock.deltaD[0][k] +
                             n1 * stock.deltaD[1][k] + n2 * stock.deltaD[2][k];
            Q = std::pow(10.0, -D);
        } else if (stock.modelType == PrintStock::ModelType::Reflection) {
            const double D = n0 * stock.deltaD[0][k] + n1 * stock.deltaD[1][k] +
                             n2 * stock.deltaD[2][k];
            Q = stock.baseSpec[k] * std::pow(10.0, -D);
        } else if (stock.modelType == PrintStock::ModelType::KM) {
            const double K = stock.kmK0[k] + n0 * stock.kmK[0][k] +
                             n1 * stock.kmK[1][k] + n2 * stock.kmK[2][k];
            const double S = stock.kmS0[k] + n0 * stock.kmS[0][k] +
                             n1 * stock.kmS[1][k] + n2 * stock.kmS[2][k];
            const double a = K / S;
            const double rInf = 1.0 / (1.0 + a + std::sqrt(a * a + 2.0 * a));
            const double eta = stock.kmSpecularIncluded ? 1.0 : 0.0;
            Q = eta * stock.kmK1 +
                (1.0 - stock.kmK1) * (1.0 - stock.kmK2) * rInf /
                    (1.0 - stock.kmK2 * rInf);
        } else {
            err.set("invalid_projection",
                    "direct spectral evaluation called on primaries stock");
            return false;
        }
        const double wLQ = wk * L[k] * Q;
        J[0] += wLQ * stdSpec.cieX[k];
        J[1] += wLQ * stdSpec.cieY[k];
        J[2] += wLQ * stdSpec.cieZ[k];
    }
    const double A[3] = {J[0] / Jy0, J[1] / Jy0, J[2] / Jy0};
    mat3Vec(T_cat, A, outXYZ_D50);
    return true;
}

std::shared_ptr<const PrintLUT3D>
getOrBakePrintLUT(const PrintStock &stock, const SpectralStandards &stdSpec,
                  const std::string &resolvedView, PrintProjectionError &err)
{
    const double *L = nullptr;
    std::string spdHash;
    if (!resolveViewSpd(stock, stdSpec, resolvedView, L, spdHash, err)) {
        return nullptr;
    }
    std::ostringstream ks;
    ks << "v1|" << stock.sha256 << "|" << resolvedView << "|" << spdHash << "|"
       << stdSpec.observerSha256 << "|" << stock.modelTypeString() << "|"
       << stock.gridSize << "|D50_0.96422_1_0.82521";
    return lutCache().getOrBake(ks.str(), stock, stdSpec, resolvedView, err);
}

void clearPrintLUTCache()
{
    lutCache().clear();
    {
        std::lock_guard<std::mutex> lock(manifestCache().mtx);
        manifestCache().loaded = false;
    }
    {
        std::lock_guard<std::mutex> lock(spectralCache().mtx);
        spectralCache().loaded = false;
    }
    stockCache().clear();
}

size_t getPrintLUTCacheBakeCount()
{
    return lutCache().bakeCount.load(std::memory_order_relaxed);
}

// ============================================================================
// Exact Section 4.1 AgX Neutral ART v1
// ============================================================================
void evalAgxNeutralV1(const double inRec2020[3], double outRec2020[3],
                      bool railLow[3], bool railHigh[3])
{
    const auto &C = agxConst();
    double ix[3];
    mat3Vec(C.I, inRec2020, ix);

    double ft[3];
    for (int c = 0; c < 3; ++c) {
        const double v = ix[c];
        const bool lo = (v <= C.minVal);
        const bool hi = (v >= C.maxVal);
        if (railLow) {
            railLow[c] = lo;
        }
        if (railHigh) {
            railHigh[c] = hi;
        }
        if (lo) {
            ft[c] = 0.0;
        } else if (hi) {
            ft[c] = 1.0;
        } else {
            const double t = (std::log2(v / 0.18) + 10.0) / 16.5;
            if (t <= 0.0) {
                ft[c] = 0.0;
            } else if (t >= 1.0) {
                ft[c] = 1.0;
            } else {
                const double d = C.s * (t - C.p);
                const double k = (t < C.p) ? C.kLow : C.kHigh;
                ft[c] = C.q +
                        d / std::pow(1.0 + std::pow(std::fabs(d) / k, C.m),
                                     1.0 / C.m);
            }
        }
    }

    double of[3];
    mat3Vec(C.O, ft, of);
    for (int c = 0; c < 3; ++c) {
        outRec2020[c] = (of[c] > 0.0) ? std::pow(of[c], 2.4) : 0.0;
    }
}

// ============================================================================
// Core Stage 3 pixel execution
// ============================================================================
bool applyPrintProjection(
    Imagefloat *img, const procparams::PrintProjectionParams &pp,
    bool multiThread, PrintProjectionError &err,
    PrintProjectionMetrics *metrics, const PrintProjectionRegion *metricsRegion,
    const PrintStockAccessPolicy *accessPolicy)
{
    err.clear();
    if (!pp.enabled) {
        return true;
    }
    if (!img) {
        err.set("invalid_projection", "null image buffer");
        return false;
    }
    if (pp.version != 1) {
        err.set("invalid_projection",
                "unsupported Print Projection version " +
                    std::to_string(pp.version));
        return false;
    }

    // Validate control bounds
    if (!std::isfinite(pp.printExposureEV) || pp.printExposureEV < -8.0 ||
        pp.printExposureEV > 8.0 || !std::isfinite(pp.preflash) ||
        pp.preflash < 0.0 || pp.preflash > 1.0 ||
        !std::isfinite(pp.printGamma) || pp.printGamma < 0.25 ||
        pp.printGamma > 4.0 || !std::isfinite(pp.viewingFlare) ||
        pp.viewingFlare < 0.0 || pp.viewingFlare > 0.20) {
        err.set("invalid_projection",
                "print projection control out of valid range");
        return false;
    }
    for (int c = 0; c < 3; ++c) {
        if (!std::isfinite(pp.lightsRGB[c]) || pp.lightsRGB[c] < -100.0 ||
            pp.lightsRGB[c] > 100.0) {
            err.set("invalid_projection",
                    "lightsRGB control out of [-100, 100]");
            return false;
        }
    }

    img->setMode(Imagefloat::Mode::RGB, multiThread);
    img->syncCpuForWrite();

    const int W = img->getWidth();
    const int H = img->getHeight();

    // Half-open metrics region [rx0, rx1) x [ry0, ry1)
    const bool useRegion = (metrics != nullptr && metricsRegion != nullptr &&
                            metricsRegion->active());
    const int rx0 = useRegion ? std::max(0, std::min(W, metricsRegion->x0)) : 0;
    const int ry0 = useRegion ? std::max(0, std::min(H, metricsRegion->y0)) : 0;
    const int rx1 =
        useRegion ? std::max(rx0, std::min(W, metricsRegion->x1)) : W;
    const int ry1 =
        useRegion ? std::max(ry0, std::min(H, metricsRegion->y1)) : H;
    const uint64_t metricsPixelCount =
        uint64_t(rx1 - rx0) * uint64_t(ry1 - ry0);

    // Working space matrices, white-normalized to canonical PCS_D50 in both
    // directions so neutral 0.18 and clear white 1.0 never drift across spaces.
    const Glib::ustring wsName = img->colorSpace();
    const bool isRec2020 = (wsName == "Rec2020");
    double Ws[3][3], WsInv[3][3], W20[3][3], W20Inv[3][3];
    if (!workingMatrixNormalizedD50(wsName, Ws, WsInv, err) ||
        !workingMatrixNormalizedD50("Rec2020", W20, W20Inv, err)) {
        return false;
    }
    double workToRec2020[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    double rec2020ToWork[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    if (!isRec2020) {
        mat3Mul(W20Inv, Ws, workToRec2020);
        mat3Mul(WsInv, W20, rec2020ToWork);
    }

    // ------------------------------------------------------------------------
    // Path A: AgX Neutral ART v1 (Section 4.1)
    // ------------------------------------------------------------------------
    if (pp.target == procparams::PrintProjectionParams::Target::AgxNeutralV1) {
        if (pp.view != procparams::PrintProjectionParams::View::Stock &&
            pp.view != procparams::PrintProjectionParams::View::Fixed) {
            err.set("unsupported_view",
                    std::string("agx_neutral_v1 only supports view \"stock\" "
                                "or \"fixed\" (got \"") +
                        procparams::PrintProjectionParams::viewToString(
                            pp.view) +
                        "\")");
            return false;
        }

        std::atomic<uint64_t> nonfiniteCount{0};
        uint64_t lowHits[3] = {0, 0, 0};
        uint64_t highHits[3] = {0, 0, 0};
        const bool collectMetrics = (metrics != nullptr);

#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
        {
            uint64_t locLow[3] = {0, 0, 0};
            uint64_t locHigh[3] = {0, 0, 0};
            uint64_t locBad = 0;

#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
            for (int y = 0; y < H; ++y) {
                float *rr = img->r(y);
                float *rg = img->g(y);
                float *rb = img->b(y);
                const bool inRow = collectMetrics && (y >= ry0 && y < ry1);
                for (int x = 0; x < W; ++x) {
                    const double rIn = rr[x];
                    const double gIn = rg[x];
                    const double bIn = rb[x];
                    if (!std::isfinite(rIn) || !std::isfinite(gIn) ||
                        !std::isfinite(bIn)) {
                        ++locBad;
                        continue;
                    }
                    double rgb20[3] = {rIn / 65535.0, gIn / 65535.0,
                                       bIn / 65535.0};
                    if (!isRec2020) {
                        mat3Vec(workToRec2020, rgb20, rgb20);
                    }
                    double out20[3];
                    bool rLo[3], rHi[3];
                    evalAgxNeutralV1(rgb20, out20, rLo, rHi);
                    if (inRow && x >= rx0 && x < rx1) {
                        for (int c = 0; c < 3; ++c) {
                            if (rLo[c]) {
                                ++locLow[c];
                            }
                            if (rHi[c]) {
                                ++locHigh[c];
                            }
                        }
                    }
                    double outW[3] = {out20[0], out20[1], out20[2]};
                    if (!isRec2020) {
                        mat3Vec(rec2020ToWork, out20, outW);
                    }
                    rr[x] = static_cast<float>(outW[0] * 65535.0);
                    rg[x] = static_cast<float>(outW[1] * 65535.0);
                    rb[x] = static_cast<float>(outW[2] * 65535.0);
                }
            }
            if (locBad) {
                nonfiniteCount.fetch_add(locBad, std::memory_order_relaxed);
            }
#ifdef _OPENMP
#pragma omp critical
#endif
            {
                for (int c = 0; c < 3; ++c) {
                    lowHits[c] += locLow[c];
                    highHits[c] += locHigh[c];
                }
            }
        }

        if (nonfiniteCount.load() > 0) {
            err.set("nonfinite_pixel",
                    "rejected " + std::to_string(nonfiniteCount.load()) +
                        " non-finite pixels at printProjection");
            return false;
        }
        if (metrics) {
            *metrics = PrintProjectionMetrics();
            metrics->isAgx = true;
            metrics->totalPixels = metricsPixelCount;
            for (int c = 0; c < 3; ++c) {
                metrics->agxLowRailHits[c] = lowHits[c];
                metrics->agxHighRailHits[c] = highHits[c];
            }
            metrics->effectiveDrt = "agx_neutral_v1";
            metrics->modelType = "analytic";
            metrics->quality = "analytic";
            metrics->actualView = "fixed";
        }
        return true;
    }

    // ------------------------------------------------------------------------
    // Path B: Print Stock (built-in or custom)
    // ------------------------------------------------------------------------
    PrintStock stock;
    if (pp.target == procparams::PrintProjectionParams::Target::Custom) {
        if (pp.stockURI.empty()) {
            err.set("stock_missing",
                    "custom print projection requires StockURI");
            return false;
        }
        if (pp.stockSHA256.empty()) {
            err.set("stock_invalid",
                    "custom print projection requires pinned lowercase "
                    "StockSHA256");
            return false;
        }
        if (!validatePrintStockFile(pp.stockURI, stock, err, accessPolicy)) {
            return false;
        }
        if (stock.sha256 != pp.stockSHA256.raw()) {
            err.set("stock_changed",
                    "custom stock SHA-256 mismatch (expected " +
                        pp.stockSHA256.raw() + ", actual " + stock.sha256 +
                        ")");
            return false;
        }
    } else {
        if (!loadBuiltInPrintStock(pp.target, stock, err)) {
            return false;
        }
    }

    // Resolve view against stock's allowed views
    std::string resolvedView;
    if (pp.view == procparams::PrintProjectionParams::View::Stock) {
        resolvedView = stock.defaultView;
    } else {
        resolvedView = procparams::PrintProjectionParams::viewToString(pp.view);
        if (std::find(stock.allowedViews.begin(), stock.allowedViews.end(),
                      resolvedView) == stock.allowedViews.end()) {
            err.set("unsupported_view",
                    "view \"" + resolvedView + "\" is not allowed for stock \"" +
                        stock.id + "\"");
            return false;
        }
    }

    // Prepare optical output backend (direct primaries vs 3D tetrahedral LUT)
    std::shared_ptr<const PrintLUT3D> lut;
    std::string standardsSha256;
    if (stock.modelType != PrintStock::ModelType::Primaries) {
        SpectralStandards stdSpec;
        if (!loadSpectralStandards(stdSpec, err)) {
            return false;
        }
        standardsSha256 = stdSpec.fileSha256;
        lut = getOrBakePrintLUT(stock, stdSpec, resolvedView, err);
        if (!lut) {
            return false;
        }
    }

    // Combined input matrix M_in = B * W20_norm^-1 * Ws_norm
    double M_in[3][3];
    mat3Mul(stock.sceneMatrix, workToRec2020, M_in);

    // Output conversion from Bradford-adapted D50 PCS XYZ U(n) to working RGB:
    // Ws and WsInv are exact white-normalized inverses (Ws * [1,1,1] == PCS_D50),
    // so WsInv maps PCS_D50 -> [1,1,1] exactly with zero scale drift.
    double pcsToWork[3][3];
    std::memcpy(pcsToWork, WsInv, sizeof(pcsToWork));

    // Precompute exposure constants (Section 2.2)
    constexpr double rReg = 1.0 / 65536.0;
    constexpr double invOnePlusR = 1.0 / (1.0 + rReg);
    constexpr double invEg = 1.0 / 0.18;
    constexpr double invLn10 = 1.0 / 2.30258509299404568402;
    constexpr double log10Of2 = 0.30102999566398119521;

    const double g = pp.printGamma;
    const double pLog10 = pp.printExposureEV * log10Of2;
    const double f = pp.preflash;
    const double v = pp.viewingFlare;
    const double invOnePlusV = 1.0 / (1.0 + v);
    const double flareWork = v * invOnePlusV;

    const double lightOffset[3] = {0.025 * pp.lightsRGB[0],
                                   0.025 * pp.lightsRGB[1],
                                   0.025 * pp.lightsRGB[2]};
    const double gBeta[3] = {g * stock.beta[0], g * stock.beta[1],
                             g * stock.beta[2]};

    const bool fastDiagNoFlash = stock.layerMixIsIdentity && (f == 0.0);

    // Precompute log10(K_ij) for positive entries & log10(f * q_i)
    double logK[3][3];
    bool kPos[3][3];
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            kPos[i][j] = (stock.layerMix[i][j] > 0.0);
            logK[i][j] = kPos[i][j] ? std::log10(stock.layerMix[i][j]) : 0.0;
        }
    }
    double logFlash[3] = {0.0, 0.0, 0.0};
    bool flashPos[3] = {false, false, false};
    for (int i = 0; i < 3; ++i) {
        const double fq = f * stock.flashRatio[i];
        if (fq > 0.0) {
            flashPos[i] = true;
            logFlash[i] = std::log10(fq);
        }
    }

    // For primaries, precombine pcsToWork * primariesToXYZ_D50
    double primToWork[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    if (stock.modelType == PrintStock::ModelType::Primaries) {
        mat3Mul(pcsToWork, stock.primariesToXYZ_D50, primToWork);
    }

    const double deltaD[3] = {stock.curves[0].deltaD, stock.curves[1].deltaD,
                              stock.curves[2].deltaD};

    std::atomic<uint64_t> nonfiniteCount{0};
    uint64_t negVirtCount = 0;
    uint64_t lowHits[3] = {0, 0, 0};
    uint64_t highHits[3] = {0, 0, 0};
    const bool collectMetrics = (metrics != nullptr);

#ifdef _OPENMP
#pragma omp parallel if (multiThread)
#endif
    {
        uint64_t locBad = 0;
        uint64_t locNegVirt = 0;
        uint64_t locLow[3] = {0, 0, 0};
        uint64_t locHigh[3] = {0, 0, 0};

#ifdef _OPENMP
#pragma omp for schedule(dynamic, 16)
#endif
        for (int y = 0; y < H; ++y) {
            float *rr = img->r(y);
            float *rg = img->g(y);
            float *rb = img->b(y);
            const bool inRow = collectMetrics && (y >= ry0 && y < ry1);
            for (int x = 0; x < W; ++x) {
                const double rIn = rr[x];
                const double gIn = rg[x];
                const double bIn = rb[x];
                if (!std::isfinite(rIn) || !std::isfinite(gIn) ||
                    !std::isfinite(bIn)) {
                    ++locBad;
                    continue;
                }
                const bool inRegion = inRow && (x >= rx0 && x < rx1);
                const double wRgb[3] = {rIn / 65535.0, gIn / 65535.0,
                                        bIn / 65535.0};
                double bx[3];
                mat3Vec(M_in, wRgb, bx);

                bool anyNeg = false;
                double a[3];
                for (int j = 0; j < 3; ++j) {
                    double u = bx[j];
                    if (u < 0.0) {
                        anyNeg = true;
                        u = 0.0;
                    }
                    const double ratio = u * invEg;
                    double z;
                    if (std::fabs(ratio - 1.0) < 0.25) {
                        z = std::log1p((ratio - 1.0) * invOnePlusR) * invLn10;
                    } else {
                        z = std::log10((ratio + rReg) * invOnePlusR);
                    }
                    a[j] = -gBeta[j] * z + lightOffset[j];
                }
                if (anyNeg && inRegion) {
                    ++locNegVirt;
                }

                double hVal[3];
                if (fastDiagNoFlash) {
                    for (int i = 0; i < 3; ++i) {
                        hVal[i] = stock.grayLogH[i] + pLog10 + a[i];
                    }
                } else {
                    for (int i = 0; i < 3; ++i) {
                        double exps[4];
                        int cnt = 0;
                        double maxE = -1e300;
                        for (int j = 0; j < 3; ++j) {
                            if (kPos[i][j]) {
                                const double e = pLog10 + logK[i][j] + a[j];
                                exps[cnt++] = e;
                                if (e > maxE) {
                                    maxE = e;
                                }
                            }
                        }
                        if (flashPos[i]) {
                            const double e = logFlash[i];
                            exps[cnt++] = e;
                            if (e > maxE) {
                                maxE = e;
                            }
                        }
                        double sum = 0.0;
                        for (int k = 0; k < cnt; ++k) {
                            sum += std::pow(10.0, exps[k] - maxE);
                        }
                        hVal[i] = stock.grayLogH[i] + maxE + std::log10(sum);
                    }
                }

                double n[3];
                for (int i = 0; i < 3; ++i) {
                    bool loH = false, hiH = false;
                    n[i] = stock.curves[i].evalNorm(hVal[i], loH, hiH);
                    if (inRegion) {
                        if (loH) {
                            ++locLow[i];
                        }
                        if (hiH) {
                            ++locHigh[i];
                        }
                    }
                }

                double outW[3];
                if (stock.modelType == PrintStock::ModelType::Primaries) {
                    const double t[3] = {std::pow(10.0, -n[0] * deltaD[0]),
                                         std::pow(10.0, -n[1] * deltaD[1]),
                                         std::pow(10.0, -n[2] * deltaD[2])};
                    mat3Vec(primToWork, t, outW);
                } else {
                    double uXYZ[3];
                    lut->evalTetra(n[0], n[1], n[2], uXYZ);
                    mat3Vec(pcsToWork, uXYZ, outW);
                }

                // Viewing flare V = (U + v*P) / (1 + v) => in working space:
                // outW' = outW / (1 + v) + v / (1 + v) * [1, 1, 1]
                rr[x] = static_cast<float>(
                    (outW[0] * invOnePlusV + flareWork) * 65535.0);
                rg[x] = static_cast<float>(
                    (outW[1] * invOnePlusV + flareWork) * 65535.0);
                rb[x] = static_cast<float>(
                    (outW[2] * invOnePlusV + flareWork) * 65535.0);
            }
        }

        if (locBad) {
            nonfiniteCount.fetch_add(locBad, std::memory_order_relaxed);
        }
#ifdef _OPENMP
#pragma omp critical
#endif
        {
            negVirtCount += locNegVirt;
            for (int c = 0; c < 3; ++c) {
                lowHits[c] += locLow[c];
                highHits[c] += locHigh[c];
            }
        }
    }

    if (nonfiniteCount.load() > 0) {
        err.set("nonfinite_pixel",
                "rejected " + std::to_string(nonfiniteCount.load()) +
                    " non-finite pixels at printProjection");
        return false;
    }

    if (metrics) {
        *metrics = PrintProjectionMetrics();
        metrics->isAgx = false;
        metrics->totalPixels = metricsPixelCount;
        metrics->negativeVirtualPixels = negVirtCount;
        for (int c = 0; c < 3; ++c) {
            metrics->hdLowHits[c] = lowHits[c];
            metrics->hdHighHits[c] = highHits[c];
        }
        metrics->effectiveDrt = stock.id;
        metrics->stockSha256 = stock.sha256;
        metrics->standardsSha256 = standardsSha256;
        metrics->modelType = stock.modelTypeString();
        metrics->quality = stock.provenance.method;
        metrics->actualView = resolvedView;
    }
    return true;
}

// ============================================================================
// ImProcFunctions::printProjection step hook
// ============================================================================
void ImProcFunctions::printProjection(Imagefloat *img)
{
    if (!params->printProjection.enabled) {
        return;
    }

    PrintProjectionError err;
    PrintProjectionMetrics metrics;
    const bool ok = applyPrintProjection(
        img, params->printProjection, multiThread, err,
        printProjectionMetricsOut_ ? &metrics : nullptr,
        printProjectionRegion_.active() ? &printProjectionRegion_ : nullptr,
        printProjectionAccessPolicy_);
    if (!ok) {
        printProjectionFailed_ = true;
        printProjectionErrorCode_ = err.code;
        printProjectionError_ = err.full();
        if (plistener) {
            plistener->error(Glib::ustring::compose(
                "%1 - %2", art::utils::M("TP_PRINTPROJECTION_LABEL"),
                Glib::ustring(printProjectionError_)));
        } else {
            std::cerr << "Print Projection error: " << printProjectionError_
                      << std::endl;
        }
        return;
    }
    printProjectionApplied_ = true;
    if (printProjectionMetricsOut_) {
        *printProjectionMetricsOut_ = std::move(metrics);
    }
}

// ============================================================================
// Section 4.2 DestGamutCompressor
// ============================================================================
bool DestGamutCompressor::initMatrix(const double mDest[3][3],
                                     const double wSrc[3][3])
{
    valid_ = false;
    double mDestInv[3][3];
    if (!mat3Inv(mDest, mDestInv)) {
        return false;
    }
    // Normalized colorant Y weights from row 1 of M_d
    const double wy0 = mDest[1][0];
    const double wy1 = mDest[1][1];
    const double wy2 = mDest[1][2];
    const double wySum = wy0 + wy1 + wy2;
    if (!(wy0 > 0.0 && wy1 > 0.0 && wy2 > 0.0 && wySum > 0.0)) {
        return false;
    }
    w_[0] = wy0 / wySum;
    w_[1] = wy1 / wySum;
    w_[2] = wy2 / wySum;

    double M[3][3];
    mat3Mul(mDestInv, wSrc, M);

    // Check neutral white compatibility: M * [1,1,1] should be close to [1,1,1]
    const double ones[3] = {1.0, 1.0, 1.0};
    double whiteOut[3];
    mat3Vec(M, ones, whiteOut);
    for (int i = 0; i < 3; ++i) {
        if (!std::isfinite(whiteOut[i]) ||
            std::fabs(whiteOut[i] - 1.0) > 5e-3) {
            return false;
        }
    }
    // Pin neutral white for tiny matrix rounding (< 5e-3) so neutral gray maps
    // to exact neutral gray in destination RGB
    for (int i = 0; i < 3; ++i) {
        const double invW = 1.0 / whiteOut[i];
        for (int j = 0; j < 3; ++j) {
            workToDest_[i][j] = static_cast<float>(M[i][j] * invW);
        }
    }
    valid_ = true;
    return true;
}

bool DestGamutCompressor::init(cmsHPROFILE oprof,
                               const procparams::ColorManagementParams &icm,
                               const Glib::ustring &workingSpace)
{
    valid_ = false;
    if (!oprof) {
        return false;
    }
    if (icm.outputIntent != RI_RELATIVE) {
        return false;
    }
    Mat33<float> mdF;
    float g = 0.f, s = 0.f;
    if (!ICCStore::getProfileMatrix(oprof, mdF) ||
        !ICCStore::getProfileParametricTRC(oprof, g, s)) {
        return false;
    }
    if (icm.outputBPC && !destBlackPointIsZeroPP(oprof, int(icm.outputIntent))) {
        return false;
    }
    double md[3][3], ws[3][3], wsInv[3][3];
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            md[i][j] = static_cast<double>(mdF[i][j]);
        }
    }
    PrintProjectionError wsErr;
    if (!workingMatrixNormalizedD50(workingSpace, ws, wsInv, wsErr)) {
        return false;
    }
    return initMatrix(md, ws);
}

bool DestGamutCompressor::mapLinearDest(float &r, float &g, float &b) const
{
    const float origR = r;
    const float origG = g;
    const float origB = b;
    const double c0 = static_cast<double>(r);
    const double c1 = static_cast<double>(g);
    const double c2 = static_cast<double>(b);
    const double Y = w_[0] * c0 + w_[1] * c1 + w_[2] * c2;
    if (!(Y > 0.0)) {
        r = g = b = 0.f;
        return (std::fabs(c0) > 1e-6 || std::fabs(c1) > 1e-6 ||
                std::fabs(c2) > 1e-6);
    }
    if (Y >= 1.0) {
        r = g = b = 1.f;
        return (std::fabs(c0 - 1.0) > 1e-6 || std::fabs(c1 - 1.0) > 1e-6 ||
                std::fabs(c2 - 1.0) > 1e-6);
    }
    const double d0 = c0 - Y;
    const double d1 = c1 - Y;
    const double d2 = c2 - Y;

    const double invOneMinusY = 1.0 / (1.0 - Y);
    const double invY = 1.0 / Y;

    double rho = 0.0;
    auto upd = [&](double d) {
        if (d > 0.0) {
            const double t = d * invOneMinusY;
            if (t > rho) {
                rho = t;
            }
        } else if (d < 0.0) {
            const double t = -d * invY;
            if (t > rho) {
                rho = t;
            }
        }
    };
    upd(d0);
    upd(d1);
    upd(d2);

    constexpr double a = 0.90;
    if (rho > a) {
        const double diff = rho - a;
        const double rhoP = a + (1.0 - a) * diff / (diff + (1.0 - a));
        const double scale = rhoP / rho;
        r = static_cast<float>(Y + d0 * scale);
        g = static_cast<float>(Y + d1 * scale);
        b = static_cast<float>(Y + d2 * scale);
        return (r != origR || g != origG || b != origB);
    }
    return false;
}

bool DestGamutCompressor::mapWorkingToDest(const float inWork[3],
                                           float outDest[3]) const
{
    float r = workToDest_[0][0] * inWork[0] + workToDest_[0][1] * inWork[1] +
              workToDest_[0][2] * inWork[2];
    float g = workToDest_[1][0] * inWork[0] + workToDest_[1][1] * inWork[1] +
              workToDest_[1][2] * inWork[2];
    float b = workToDest_[2][0] * inWork[0] + workToDest_[2][1] * inWork[1] +
              workToDest_[2][2] * inWork[2];
    const bool affected = mapLinearDest(r, g, b);
    outDest[0] = r;
    outDest[1] = g;
    outDest[2] = b;
    return affected;
}

}} // namespace art::engine
