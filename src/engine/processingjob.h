/* -*- C++ -*-
 *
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

#include "ipprintprojection.h"
#include "rtengine.h"

namespace art { namespace engine {

class ProcessingJobImpl: public ProcessingJob {

public:
    Glib::ustring fname;
    bool isRaw;
    InitialImage *initialImage;
    procparams::ProcParams pparams;
    bool fast;
    bool use_batch_profile;
    RenderIntent intent = RenderIntent::DISPLAY;
    bool hasPrintStockAccessPolicy = false;
    PrintStockAccessPolicy stockAccessPolicy;
    ExportAuditInfo *auditOut = nullptr;

    ProcessingJobImpl(const Glib::ustring &fn, bool iR,
                      const procparams::ProcParams &pp, bool ff,
                      bool ubp = true)
        : fname(fn), isRaw(iR), initialImage(nullptr), pparams(pp), fast(ff),
          use_batch_profile(ubp)
    {
        if (const PrintStockAccessPolicy *cur =
                ScopedPrintStockAccessPolicy::current()) {
            stockAccessPolicy = *cur;
            hasPrintStockAccessPolicy = true;
        }
    }

    ProcessingJobImpl(InitialImage *iImage, const procparams::ProcParams &pp,
                      bool ff)
        : fname(""), isRaw(true), initialImage(iImage), pparams(pp), fast(ff)
    {
        iImage->increaseRef();
        if (const PrintStockAccessPolicy *cur =
                ScopedPrintStockAccessPolicy::current()) {
            stockAccessPolicy = *cur;
            hasPrintStockAccessPolicy = true;
        }
    }

    ~ProcessingJobImpl() override
    {
        if (initialImage) {
            initialImage->decreaseRef();
        }
    }

    bool fastPipeline() const override { return fast; }
    RenderIntent renderIntent() const override { return intent; }
    void setRenderIntent(RenderIntent ri) override { intent = ri; }
    const PrintStockAccessPolicy *printStockAccessPolicy() const override
    {
        return hasPrintStockAccessPolicy ? &stockAccessPolicy : nullptr;
    }
    void setPrintStockAccessPolicy(
        const PrintStockAccessPolicy &policy) override
    {
        stockAccessPolicy = policy;
        hasPrintStockAccessPolicy = true;
    }
    ExportAuditInfo *exportAuditOut() const override { return auditOut; }
    void setExportAuditOut(ExportAuditInfo *out) override { auditOut = out; }
};

}} // namespace art::engine
