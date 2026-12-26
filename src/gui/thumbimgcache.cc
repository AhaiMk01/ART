/* -*- C++ -*-
 *
 *  This file is part of ART.
 *
 *  Copyright (c) 2023 Alberto Griggio <alberto.griggio@gmail.com>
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

#include "thumbimgcache.h"
#include "../engine/iccstore.h"
#include "../engine/image8.h"
#include "../engine/ipprintprojection.h"
#include "options.h"
#include <glib/gstdio.h>
#include <iostream>
#include <string>

namespace art { namespace gui {


extern Options options;


namespace thumbimgcache {

namespace {

std::string computeExtraIdentityKey(
    const art::engine::procparams::ProcParams &pparams)
{
    std::string key = "pp=";
    key += art::engine::computePrintProjectionAssetKey(pparams.printProjection);
    key += "|out=";
    if (pparams.icm.outputProfile.empty() ||
        pparams.icm.outputProfile ==
            art::engine::procparams::ColorManagementParams::NoICMString) {
        key += "noicm";
    } else if (pparams.icm.outputProfile ==
               art::engine::procparams::ColorManagementParams::NoProfileString) {
        key += "none";
    } else {
        auto content = art::engine::ICCStore::getInstance()->getContent(
            pparams.icm.outputProfile);
        if (!content.getData().empty()) {
            key += Glib::Checksum::compute_checksum(
                Glib::Checksum::CHECKSUM_MD5, content.getData());
        } else {
            key += "missing:";
            key += pparams.icm.outputProfile.raw();
        }
    }
    key += "|oi=" + std::to_string(int(pparams.icm.outputIntent));
    key += "|obpc=" + std::string(pparams.icm.outputBPC ? "1" : "0");
    key += "|mbpc=" + std::string(options.rtSettings.monitorBPC ? "1" : "0");
    return key;
}

} // namespace

/******************************************************************************
 * file format:
 *
 * "ART4\n" header
 * length + monitor hash (monitor profile content + intent + BPC)
 * length + extra identity key (print projection stock/standards + output ICC + monitor BPC)
 * size of the procparams
 * compressed procparams
 * width
 * height
 * image data
 ******************************************************************************/
art::engine::IImage8 *load(const Glib::ustring &cache_fname,
                        const art::engine::procparams::ProcParams &pparams, int h)
{
    if (!options.thumb_cache_processed) {
        return nullptr;
    }

    const std::string curExtra = computeExtraIdentityKey(pparams);
    if (pparams.printProjection.enabled &&
        curExtra.compare(0, 7, "pp=err|") == 0) {
        return nullptr;
    }

    Glib::ustring fname = cache_fname + ".artt";

    if (!Glib::file_test(fname, Glib::FILE_TEST_EXISTS)) {
        return nullptr;
    }

    FILE *f = g_fopen(fname.c_str(), "rb");

    if (!f) {
        return nullptr;
    }

    // header
    char buffer[64];
    if (!fgets(buffer, 6, f) || strcmp(buffer, "ART4\n") != 0) {
        fclose(f);
        return nullptr;
    }

    // monitor hash (length-prefixed)
    guint32 monLen = 0;
    if (fread(&monLen, 1, sizeof(guint32), f) < sizeof(guint32) ||
        monLen > 1024) {
        fclose(f);
        return nullptr;
    }
    std::string cachedMonitorHash(monLen, '\0');
    if (monLen > 0 &&
        fread(&cachedMonitorHash[0], 1, monLen, f) < monLen) {
        fclose(f);
        return nullptr;
    }
    if (cachedMonitorHash !=
        art::engine::ICCStore::getInstance()->getThumbnailMonitorHash()) {
        fclose(f);
        return nullptr;
    }

    // extra identity key (print projection assets + actual output ICC + monitor BPC)
    guint32 extraLen = 0;
    if (fread(&extraLen, 1, sizeof(guint32), f) < sizeof(guint32) ||
        extraLen > 65536) {
        fclose(f);
        return nullptr;
    }
    std::string cachedExtra(extraLen, '\0');
    if (extraLen > 0 &&
        fread(&cachedExtra[0], 1, extraLen, f) < extraLen) {
        fclose(f);
        return nullptr;
    }
    if (cachedExtra != curExtra) {
        fclose(f);
        return nullptr;
    }

    // size of the profile data
    guint32 profsz = 0;
    if (fread(&profsz, 1, sizeof(guint32), f) < sizeof(guint32)) {
        fclose(f);
        return nullptr;
    }

    art::engine::procparams::ProcParams imgparams;
    {
        std::vector<uint8_t> profzdata(profsz);
        if (fread(&profzdata[0], sizeof(uint8_t), profsz, f) < profsz) {
            fclose(f);
            return nullptr;
        }
        std::string profdata = art::engine::decompress(profzdata);
        if (!imgparams.from_data(profdata.c_str())) {
            fclose(f);
            return nullptr;
        }
    }
    if (imgparams != pparams) {
        fclose(f);
        return nullptr;
    }

    guint32 width = 0, height = 0;

    if (fread(&width, 1, sizeof(guint32), f) < sizeof(guint32)) {
        fclose(f);
        return nullptr;
    }

    if (fread(&height, 1, sizeof(guint32), f) < sizeof(guint32)) {
        fclose(f);
        return nullptr;
    }

    if (std::min(width, height) <= 0) {
        fclose(f);
        return nullptr;
    }

    if (guint32(h) != height) {
        fclose(f);
        return nullptr;
    }

    art::engine::Image8 *image = new art::engine::Image8(width, height);
    image->readData(f);
    fclose(f);

    // if (guint32(h) < height) {
    //     int w = int(float(width) * float(guint32(h) / height));
    //     art::engine::Image8 *resized = new art::engine::Image8(w, h);
    //     image->resizeImgTo<>(w, h, art::engine::TI_Nearest, resized);
    //     delete image;
    //     image = resized;
    // }

    if (options.rtSettings.verbose > 1) {
        std::cout << "read from cache: " << fname << " " << width << "x"
                  << height << std::endl;
    }

    return image;
}

bool store(const Glib::ustring &cache_fname,
           const art::engine::procparams::ProcParams &pparams,
           art::engine::IImage8 *img)
{
    if (!img || !options.thumb_cache_processed) {
        return false;
    }

    Glib::ustring fname = cache_fname + ".artt";

    // P2 G: Use the render-time captured identity; reject failed renders or
    // assets/monitor settings that mutated between render and cache publication.
    art::engine::RenderedThumbnailIdentity captured;
    const bool hasCaptured =
        art::engine::takeRenderedThumbnailIdentity(img, captured);
    const std::string curMonitorHash =
        art::engine::ICCStore::getInstance()->getThumbnailMonitorHash();
    const std::string curExtraKey = computeExtraIdentityKey(pparams);

    if (hasCaptured) {
        if (!captured.valid || captured.monitorHash != curMonitorHash ||
            captured.extraIdentityKey != curExtraKey) {
            g_unlink(fname.c_str());
            return false;
        }
    } else if (pparams.printProjection.enabled &&
               curExtraKey.compare(0, 7, "pp=err|") == 0) {
        g_unlink(fname.c_str());
        return false;
    }

    const std::string &monHash =
        hasCaptured ? captured.monitorHash : curMonitorHash;
    const std::string &extraKey =
        hasCaptured ? captured.extraIdentityKey : curExtraKey;

    FILE *f = g_fopen(fname.c_str(), "wb");

    if (!f) {
        return false;
    }

    fputs("ART4\n", f);
    guint32 monLen = guint32(monHash.size());
    fwrite(&monLen, sizeof(guint32), 1, f);
    if (monLen > 0) {
        fwrite(monHash.data(), 1, monLen, f);
    }
    guint32 extraLen = guint32(extraKey.size());
    fwrite(&extraLen, sizeof(guint32), 1, f);
    if (extraLen > 0) {
        fwrite(extraKey.data(), 1, extraLen, f);
    }
    std::vector<uint8_t> profzdata = art::engine::compress(pparams.to_data(), 1);
    guint32 profsz = guint32(profzdata.size());
    fwrite(&profsz, sizeof(guint32), 1, f);
    fwrite(&profzdata[0], sizeof(uint8_t), profsz, f);

    guint32 w = guint32(img->getWidth());
    guint32 h = guint32(img->getHeight());
    fwrite(&w, sizeof(guint32), 1, f);
    fwrite(&h, sizeof(guint32), 1, f);

    img->writeData(f);

    fclose(f);

    if (options.rtSettings.verbose > 1) {
        std::cout << "saved in cache: " << fname << " " << w << "x" << h
                  << std::endl;
    }

    return true;
}

} // namespace thumbimgcache
 // namespace art


} } // namespace art::gui
