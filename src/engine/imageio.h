/* -*- C++ -*-
 *  This file is part of ART.
 *
 *  Copyright (c) 2004-2010 Gabor Horvath <hgabor@rawtherapee.com>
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

#define IMIO_SUCCESS 0
#define IMIO_CANNOTREADFILE 1
#define IMIO_INVALIDHEADER 2
#define IMIO_HEADERERROR 3
#define IMIO_READERROR 4
#define IMIO_VARIANTNOTSUPPORTED 5
#define IMIO_FILETYPENOTSUPPORTED 6
#define IMIO_CANNOTWRITEFILE 7

#include "colortemp.h"
#include "iimage.h"
#include "imagedimensions.h"
#include "imageformat.h"
#include "metadata.h"
#include "procparams.h"
#include "rtengine.h"
#include <glibmm.h>

namespace art { namespace engine {

class ProgressListener;
class Imagefloat;

class ImageIO: virtual public ImageDatas {

protected:
    ProgressListener *pl;
    cmsHPROFILE embProfile;
    char *profileData;
    int profileLength;
    char *loadedProfileData;
    bool loadedProfileDataJpg;
    int loadedProfileLength;
    art::utils::MyMutex imutex;
    IIOSampleFormat sampleFormat;
    IIOSampleArrangement sampleArrangement;
    Exiv2Metadata metadataInfo;
    // Set by a Cineon export so the TIFF is not tagged as sRGB/linear ICC.
    Glib::ustring saveAnnotation;
    bool omitUnprofiledSrgbTag;

private:
    void deleteLoadedProfileData();

public:
    static Glib::ustring errorMsg[6];

    ImageIO()
        : pl(nullptr), embProfile(nullptr), profileData(nullptr),
          profileLength(0), loadedProfileData(nullptr),
          loadedProfileDataJpg(false),
          loadedProfileLength(0), // iptc(nullptr), exifRoot (nullptr),
          sampleFormat(IIOSF_UNKNOWN), sampleArrangement(IIOSA_UNKNOWN),
          omitUnprofiledSrgbTag(false)
    {
    }

    ~ImageIO() override;

    void setProgressListener(ProgressListener *l);
    void setSampleFormat(IIOSampleFormat sFormat);
    IIOSampleFormat getSampleFormat() const;
    void setSampleArrangement(IIOSampleArrangement sArrangement);
    IIOSampleArrangement getSampleArrangement() const;

    virtual void getStdImage(const ColorTemp &ctemp, int tran,
                             Imagefloat *image, PreviewProps pp) const = 0;
    virtual int getBPS() const = 0;
    virtual void getScanline(int row, unsigned char *buffer, int bps,
                             bool isFloat = false) const = 0;
    virtual void setScanline(int row, unsigned char *buffer, int bps,
                             unsigned int numSamples = 3) = 0;
    virtual const char *getType() const = 0;

    int load(const Glib::ustring &fname, int maxw_hint = 0, int maxh_hint = 0);
    int save(const Glib::ustring &fname) const;

    int loadPNG(const Glib::ustring &fname);
    int loadJPEG(const Glib::ustring &fname, int maxw_hint = 0,
                 int maxh_hint = 0);
    int loadTIFF(const Glib::ustring &fname);
    static int getPNGSampleFormat(const Glib::ustring &fname,
                                  IIOSampleFormat &sFormat,
                                  IIOSampleArrangement &sArrangement);
    static int getTIFFSampleFormat(const Glib::ustring &fname,
                                   IIOSampleFormat &sFormat,
                                   IIOSampleArrangement &sArrangement);

    // If maxw_hint and maxh_hint are > 0, the image may be decoded at a
    // reduced size (1/2, 1/4 or 1/8, via libjpeg's scaled IDCT) as long as it
    // stays at least maxw_hint x maxh_hint pixels.
    // If scale_denom is not null, it gets the reduction factor used (1 if the
    // image was decoded at full size).
    int loadJPEGFromMemory(const char *buffer, int bufsize, int maxw_hint = 0,
                           int maxh_hint = 0, int *scale_denom = nullptr);
    int loadPPMFromMemory(const char *buffer, int width, int height, bool swap,
                          int bps);

    int savePNG(const Glib::ustring &fname, int bps = -1,
                bool uncompressed = false) const;
    int saveJPEG(const Glib::ustring &fname, int quality = 100,
                 int subSamp = 3) const;
    int saveTIFF(const Glib::ustring &fname, int bps = -1, bool isFloat = false,
                 bool uncompressed = false) const;

    cmsHPROFILE getEmbeddedProfile() const;
    void getEmbeddedProfileData(int &length, unsigned char *&pdata) const;

    void setMetadata(const Exiv2Metadata &info) { metadataInfo = info; }
    void setOutputProfile(const char *pdata, int plen);
    void setSaveAnnotation(const Glib::ustring &text);

    bool saveMetadata(const Glib::ustring &fname) const;

    art::utils::MyMutex &mutex();
};

}} // namespace art::engine
