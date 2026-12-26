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

#include "editsession.h"
#include "../image8.h"
#include "../imgiomanager.h"
#include "../improccoordinator.h"
#include "../profilestore.h"
#include "metadata_json.h"
#include "../refreshmap.h"
#include "../stagecache.h"
#include "../threadpool.h"
#include "../../utils/multilangmgr.h"
#include "../../utils/pathutils.h"
#include "../eventmapper.h"
#include "../exporter.h"
#include "../fastexport.h"
#include <algorithm>
#include <glib/gstdio.h>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <thread>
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
#  include <sys/stat.h>
#endif

namespace art { namespace engine {

namespace pp = art::engine::procparams;
namespace eng = art::engine;

namespace {

// receives the rendered window of a preview
class PreviewCatcher: public eng::DetailedCropListener {
public:
    PreviewCatcher(int cx, int cy, int cw, int ch, int skip):
        cx_(cx), cy_(cy), cw_(cw), ch_(ch), skip_(skip), ready_(false),
        failed_(false), w_(0), h_(0)
    {
    }

    // wait for another window
    void reset(int cx, int cy, int cw, int ch, int skip)
    {
        std::lock_guard<std::mutex> lck(mtx_);
        cx_ = cx;
        cy_ = cy;
        cw_ = cw;
        ch_ = ch;
        skip_ = skip;
        ready_ = false;
        failed_ = false;
        error_.clear();
    }

    void getWindow(int &cx, int &cy, int &cw, int &ch, int &skip) override
    {
        std::lock_guard<std::mutex> lck(mtx_);
        cx = cx_;
        cy = cy_;
        cw = cw_;
        ch = ch_;
        skip = skip_;
    }

    void setDetailedCrop(eng::IImage8 *img, eng::IImage8 *imgtrue,
                         const pp::ColorManagementParams &cmp,
                         const pp::CropParams &cp, int cx, int cy, int cw,
                         int ch, int skip) override
    {
        // called from a worker thread: copy the (non-shared) data
        std::lock_guard<std::mutex> lck(mtx_);
        if (cx != cx_ || cy != cy_ || cw != cw_ || ch != ch_ ||
            skip != skip_ || !imgtrue) {
            return;
        }
        w_ = imgtrue->getWidth();
        h_ = imgtrue->getHeight();
        data_.assign(imgtrue->getData(), imgtrue->getData() + 3 * w_ * h_);
        failed_ = false;
        error_.clear();
        ready_ = true;
    }

    void cropFailed(const Glib::ustring &error) override
    {
        std::lock_guard<std::mutex> lck(mtx_);
        failed_ = true;
        error_ = error.empty() ? Glib::ustring("preview render failed") : error;
        ready_ = true;
    }

    bool take(std::vector<unsigned char> &data, int &w, int &h, bool &failed,
              Glib::ustring &error)
    {
        std::lock_guard<std::mutex> lck(mtx_);
        if (!ready_) {
            return false;
        }
        failed = failed_;
        error = error_;
        if (!failed_) {
            data.swap(data_);
            w = w_;
            h = h_;
        }
        return true;
    }

private:
    int cx_, cy_, cw_, ch_, skip_;
    std::mutex mtx_;
    bool ready_;
    bool failed_;
    Glib::ustring error_;
    int w_, h_;
    std::vector<unsigned char> data_;
};

std::string canonical_path_for_compare(const Glib::ustring &path)
{
    if (path.empty()) {
        return {};
    }
    char *canon = g_canonicalize_filename(path.c_str(), nullptr);
    std::string s = canon ? canon : path.raw();
    g_free(canon);
    const std::string resolved = utils::resolveSymlinks(s);
    if (resolved != s) {
        char *canon2 = g_canonicalize_filename(resolved.c_str(), nullptr);
        if (canon2) {
            s = canon2;
            g_free(canon2);
        } else {
            s = resolved;
        }
    }
#if defined(WIN32) || defined(_WIN32)
    for (char &ch : s) {
        if (ch == '/') {
            ch = '\\';
        }
    }
    gchar *folded = g_utf8_casefold(s.c_str(), -1);
    if (folded) {
        s = folded;
        g_free(folded);
    }
#else
    char *rp = realpath(s.c_str(), nullptr);
    if (rp) {
        s = rp;
        free(rp);
    } else {
        const std::string dir = Glib::path_get_dirname(s);
        const std::string base = Glib::path_get_basename(s);
        char *rdir = realpath(dir.c_str(), nullptr);
        if (rdir) {
            s = Glib::build_filename(rdir, base);
            free(rdir);
        }
    }
#endif
    return s;
}

// as ART-cli decides whether a file is a raw
bool is_raw_file(const Glib::ustring &filename)
{
    const Glib::ustring ext = utils::getExtension(filename).lowercase();
    return !(ext == "jpg" || ext == "jpeg" || ext == "tif" || ext == "tiff" ||
             ext == "png" || eng::ImageIOManager::getInstance()->canLoad(ext));
}

bool same_file_identity(const Glib::ustring &a, const Glib::ustring &b)
{
    if (a.empty() || b.empty()) {
        return false;
    }
#if defined(WIN32) || defined(_WIN32)
    auto get_info = [](const Glib::ustring &path,
                       BY_HANDLE_FILE_INFORMATION &info) -> bool {
        gunichar2 *w =
            g_utf8_to_utf16(path.c_str(), -1, nullptr, nullptr, nullptr);
        if (!w) {
            return false;
        }
        HANDLE h = CreateFileW(
            reinterpret_cast<const wchar_t *>(w),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            nullptr,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            nullptr);
        g_free(w);
        if (h == INVALID_HANDLE_VALUE) {
            return false;
        }
        const BOOL ok = GetFileInformationByHandle(h, &info);
        CloseHandle(h);
        return ok != 0;
    };
    BY_HANDLE_FILE_INFORMATION ia{}, ib{};
    if (!get_info(a, ia) || !get_info(b, ib)) {
        return false;
    }
    if (ia.dwVolumeSerialNumber == 0 && ia.nFileIndexHigh == 0 &&
        ia.nFileIndexLow == 0) {
        return false;
    }
    return ia.dwVolumeSerialNumber == ib.dwVolumeSerialNumber &&
           ia.nFileIndexHigh == ib.nFileIndexHigh &&
           ia.nFileIndexLow == ib.nFileIndexLow;
#else
    struct stat sa{}, sb{};
    if (::stat(a.c_str(), &sa) != 0 || ::stat(b.c_str(), &sb) != 0) {
        return false;
    }
    return sa.st_dev == sb.st_dev && sa.st_ino == sb.st_ino;
#endif
}

} // namespace


// The crop that renders the previews, kept between them (see renderPreview)
struct EditSession::PreviewCrop {
    PreviewCrop(): catcher(0, 0, 0, 0, 1) {}
    std::unique_ptr<eng::DetailedCrop> crop;
    PreviewCatcher catcher;
    // an update that never delivered may still be queued and hold the crop
    bool stuck = false;
};


EditSession::EditSession(Hooks hooks):
    hooks_(std::move(hooks)), is_raw_(false), dirty_(false)
{
}


Glib::ustring EditSession::paramFileFor(const Glib::ustring &imagefile) const
{
    return hooks_.paramFile(imagefile);
}

EditSession::~EditSession() { close(); }


void EditSession::close()
{
    close_preview(); // before the processor, which owns what it uses
    if (ipc_) {
        ipc_->stopProcessing();
        // the processor releases the initial image
        ipc_.reset();
    }
    model_.clear();
    fname_.clear();
    sidecar_.clear();
    dirty_ = false;
}


void EditSession::open(const Glib::ustring &filename)
{
    close();

    is_raw_ = is_raw_file(filename);

    int err = 0;
    eng::InitialImage *ii =
        eng::InitialImage::load(filename, is_raw_, &err, nullptr);
    if (!ii) {
        throw std::runtime_error("cannot load the image: " + filename);
    }

    try {
        ipc_.reset(eng::StagedImageProcessor::create(ii));
        ipc_->setPreviewScale(10); // as the editor does
        fname_ = filename;
        sidecar_ = paramFileFor(filename);
        static_cast<eng::ImProcCoordinator *>(ipc_.get())
            ->setPrintStockAccessPolicy(
                remote::buildPrintStockAccessPolicy(fname_));

        // the sidecar, if there is one, else the default profile
        pp::ProcParamsWithSnapshots saved;
        const bool have_sidecar =
            Glib::file_test(sidecar_, Glib::FILE_TEST_EXISTS) &&
            saved.load(nullptr, sidecar_) == 0;
        std::unique_ptr<pp::PartialProfile> start;
        if (have_sidecar) {
            start.reset(new pp::FullPartialProfile(saved.master));
        } else {
            start = hooks_.defaultProfile(is_raw_, ii->getMetaData());
        }

        auto params = changeParams(*start, eng::EvPhotoLoaded);
        record(params, eng::EvPhotoLoaded,
               Glib::ustring(have_sidecar ? Glib::path_get_basename(sidecar_)
                                          : std::string("(default)")));
        // history.setSnapshots(): after the EvPhotoLoaded entry, which clears
        std::vector<Model::Snapshot> snaps;
        if (have_sidecar) {
            for (auto &s : saved.snapshots) {
                snaps.push_back({s.first.raw(), s.second});
            }
        }
        model_.setSnapshots(std::move(snaps));
        model_.resetSnapshotCounter();
        dirty_ = false;
    } catch (...) {
        close();
        throw;
    }
}


bool EditSession::isReady() const
{
    return ipc_ &&
           !static_cast<const eng::ImProcCoordinator *>(ipc_.get())->is_running();
}


bool EditSession::waitReady(int timeout_ms) const
{
    const auto deadline = std::chrono::steady_clock::now() +
                          std::chrono::milliseconds(timeout_ms);
    while (ipc_) {
        if (isReady()) {
            return true;
        }
        if (std::chrono::steady_clock::now() >= deadline) {
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    return false;
}


bool EditSession::save(Glib::ustring &err)
{
    if (!ipc_) {
        err = "no image is open";
        return false;
    }
    pp::ProcParamsWithSnapshots out;
    ipc_->getParams(&out.master);
    for (auto &s : model_.snapshots()) {
        out.snapshots.emplace_back(s.name, s.params);
    }
    if (out.save(nullptr, sidecar_) != 0) {
        err = "cannot write " + sidecar_;
        return false;
    }
    dirty_ = false;
    return true;
}


pp::ProcParams EditSession::changeParams(const pp::PartialProfile &nparams,
                                         eng::ProcEvent ev)
{
    // see ToolPanelCoordinator::profileChange
    pp::ProcParams *params = ipc_->beginUpdateParams();
    pp::ProcParams merged(*params);

    // reset IPTC values when switching procparams from the history
    if (ev == eng::EvHistoryBrowsed) {
        merged.metadata.iptc.clear();
        merged.metadata.exif.clear();
    }
    nparams.applyTo(merged);

    // do not rerender the raw if nothing that affects it has changed
    bool filter_raw_refresh = false;
    if (ev != eng::EvPhotoLoaded) {
        filter_raw_refresh = (params->raw == merged.raw) &&
                             (params->lensProf == merged.lensProf) &&
                             (params->filmNegative == merged.filmNegative) &&
                             (params->wb == merged.wb) &&
                             (params->exposure.hrmode ==
                              merged.exposure.hrmode) &&
                             (params->exposure.hrblur ==
                              merged.exposure.hrblur);
    }

    // The event says what a profile can change, the profiles themselves what
    // it did: the stages, and the phases before them, that no changed tool
    // affects are not redone (by the processor, and by the crop of the
    // previews, which is told the same).
    int action = eng::RefreshMapper::getInstance()->getAction(ev);
    if (filter_raw_refresh) {
        action &= eng::ALLNORAW;
    }
    if (ev != eng::EvPhotoLoaded && incremental()) {
        action = eng::refineEarlyTodo(*params, merged, action);
    }
    *params = merged;
    ipc_->endUpdateParams(action);
    return merged;
}


void EditSession::record(const pp::ProcParams &params, eng::ProcEvent ev,
                         const Glib::ustring &descr, const std::string &merge_key)
{
    const Glib::ustring text =
        art::utils::M(ProcEventMapper::getInstance()->getHistoryMsg(ev));
    model_.procParamsChanged(params, ev, text.raw(), descr.raw(), merge_key);
}


bool EditSession::getParamsText(Glib::ustring &out)
{
    if (!ipc_) {
        return false;
    }
    pp::ProcParams params;
    ipc_->getParams(&params);
    pp::KeyFile kf;
    if (params.save(nullptr, kf, nullptr, "") != 0) {
        return false;
    }
    out = kf.to_data();
    return true;
}


bool EditSession::getInfoText(Glib::ustring &out)
{
    if (!ipc_) {
        return false;
    }
    auto md = ipc_->getInitialImage()->getMetaData();
    auto *imgsrc = ipc_->getInitialImage()->getImageSource();
    int sw = 0, sh = 0;
    imgsrc->getFullSize(sw, sh);
    pp::ProcParams params;
    ipc_->getParams(&params);
    out = Glib::ustring::compose("file: %1\n", fname_);
    out += Glib::ustring::compose("is_raw: %1\n", is_raw_ ? "true" : "false");
    out += Glib::ustring::compose("embedded_icc: %1\n",
                                  imgsrc->hasEmbeddedICC() ? "true" : "false");
    out += Glib::ustring::compose("resolved_input_trc: %1\n",
                                  imgsrc->getResolvedInputTRC(params.icm));
    out += Glib::ustring::compose("source_width: %1\nsource_height: %2\n", sw, sh);
    out += Glib::ustring::compose("full_width: %1\nfull_height: %2\n",
                                  ipc_->getFullWidth(), ipc_->getFullHeight());
    if (md) {
        out += Glib::ustring::compose("make: %1\nmodel: %2\nlens: %3\n",
                                      md->getMake(), md->getModel(),
                                      md->getLens());
        out += Glib::ustring::compose(
            "iso: %1\nf_number: %2\nfocal_length_mm: %3\nshutter_s: %4\n"
            "exposure_compensation: %5\norientation: %6\n",
            md->getISOSpeed(), md->getFNumber(), md->getFocalLen(),
            md->getShutterSpeed(), md->getExpComp(), md->getOrientation());
    }
    return true;
}


bool EditSession::getCurrentParams(pp::ProcParams &params)
{
    if (!ipc_) {
        return false;
    }
    ipc_->getParams(&params);
    return true;
}


bool EditSession::getMetadata(int makernotes, bool edits,
                              art::engine::remote::json::Value &out,
                              Glib::ustring &err)
{
    if (!ipc_) {
        err = "no image is open in the editor";
        return false;
    }
    pp::ProcParams params;
    ipc_->getParams(&params);
    try {
        out = art::engine::remote::metadataToJson(
            fname_, ipc_->getInitialImage()->getMetaData(), params, edits,
            makernotes < 0 ? hooks_.showMakernotes() : makernotes > 0);
    } catch (std::exception &e) {
        err = e.what();
        return false;
    }
    return true;
}


std::unique_ptr<pp::PartialProfile> EditSession::getDefaultProfile()
{
    if (!ipc_) {
        return nullptr;
    }
    return hooks_.defaultProfile(is_raw_,
                                 ipc_->getInitialImage()->getMetaData());
}


bool EditSession::applyProfile(const pp::PartialProfile &profile,
                               const Glib::ustring &descr)
{
    if (!isReady()) {
        return false;
    }
    auto params = changeParams(profile, eng::EvProfileChanged);
    record(params, eng::EvProfileChanged, descr);
    dirty_ = true;
    return true;
}


bool EditSession::applyProfileMerged(const pp::PartialProfile &profile,
                                     const Glib::ustring &descr,
                                     const std::string &merge_key)
{
    if (!isReady()) {
        return false;
    }
    auto params = changeParams(profile, eng::EvProfileChanged);
    record(params, eng::EvProfileChanged, descr, merge_key);
    dirty_ = true;
    return true;
}


// ART_NO_INCREMENTAL=1: do everything the event of a profile says, and render
// each preview from scratch, as it used to be (for A/B tests)
bool EditSession::incremental()
{
    const char *v = getenv("ART_NO_INCREMENTAL");
    return !(v && *v && strcmp(v, "0"));
}


void EditSession::close_preview()
{
    if (preview_) {
        if (preview_->stuck) {
            // an update that is still queued uses the crop and the catcher,
            // and the processor deletes the crop with itself: leave them
            preview_.release();
        } else {
            preview_.reset();
        }
    }
}


void EditSession::renderPreview(
    const Glib::ustring &outfile, double scale, int cx, int cy, int cw, int ch,
    std::function<void(bool, const Glib::ustring &, int, int)> done)
{
    if (!isReady()) {
        done(false, "no image ready in the editor", 0, 0);
        return;
    }
    const int fw = ipc_->getFullWidth();
    const int fh = ipc_->getFullHeight();
    if (cw <= 0 || ch <= 0) {
        cx = cy = 0;
        cw = fw;
        ch = fh;
    }
    if (cx < 0 || cy < 0 || cx + cw > fw || cy + ch > fh) {
        done(false, Glib::ustring::compose(
                        "crop out of bounds (full image is %1x%2)", fw, fh), 0, 0);
        return;
    }
    if (!(scale > 0)) {
        done(false, "invalid scale", 0, 0);
        return;
    }

    // the engine can only downscale by an integer factor: use the largest one
    // not exceeding 1/scale, and resample the result to the exact size
    const int skip = scale >= 1.0 ? 1 : std::max(1, int(std::floor(1.0 / scale)));

    // The crop is kept from one preview to the next: told what the processor
    // did in the meantime (see DetailedCrop::setIncremental), it only redoes
    // what depends on it.  With ART_NO_INCREMENTAL=1 each preview is rendered
    // by a new one (see incremental()).
    auto ipc = ipc_; // keep the processor alive for the worker
    const bool keep = incremental();
    if (preview_ && !keep) {
        close_preview();
    }
    if (!preview_) {
        preview_.reset(new PreviewCrop());
        preview_->crop.reset(ipc->createCrop(nullptr, true));
        preview_->crop->setSRGBOutput(true); // the preview is always sRGB
        preview_->crop->setIncremental(true);
    }
    eng::DetailedCrop *crop = preview_->crop.get();
    PreviewCatcher &catcher = preview_->catcher;
    catcher.reset(cx, cy, cw, ch, skip);
    crop->setListener(&catcher);
    if (crop->tryUpdate()) {
        eng::ThreadPool::add_task(eng::ThreadPool::Priority::HIGH,
                                  [ipc, crop]() { crop->fullUpdate(); });
    }

    std::vector<unsigned char> buf;
    int w = 0, h = 0;
    bool got = false;
    bool failed = false;
    Glib::ustring renderErr;
    for (int ticks = 0; ticks < 3000 && !got; ++ticks) { // 60 s
        got = catcher.take(buf, w, h, failed, renderErr);
        if (!got) {
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    }
    crop->setListener(nullptr);
    if (!got) {
        // the update task may still be queued and holds the crop: leave it
        preview_->stuck = true;
        done(false, "timeout while rendering the preview", 0, 0);
        return;
    }
    // no update in progress when the crop is used again, or deleted: it
    // would also touch the processor
    crop->waitIdle();
    preview_->stuck = false;
    if (failed) {
        done(false, renderErr, 0, 0);
        return;
    }
    if (!keep) {
        // DetailedCrop::destroy() does nothing: the crop must be deleted (its
        // destructor leaves the list of the processor and frees its buffers,
        // which are about a full image each), or every preview leaks it
        close_preview();
    }

    // the engine output covers cw/skip pixels; bring it to the requested scale
    const int ow = std::max(1, int(std::lround(cw * scale)));
    const int oh = std::max(1, int(std::lround(ch * scale)));
    eng::Image8 img(w, h);
    std::memcpy(img.data, buf.data(), size_t(3) * w * h);
    std::unique_ptr<eng::Image8> scaled;
    eng::Image8 *out = &img;
    if (ow != w || oh != h) {
        scaled.reset(new eng::Image8(ow, oh));
        img.resizeImgTo(ow, oh, eng::TI_Bilinear, scaled.get());
        out = scaled.get();
    }
    const auto dot = outfile.rfind('.');
    const Glib::ustring e =
        outfile.substr(dot == Glib::ustring::npos ? outfile.size() : dot + 1)
            .lowercase();
    const int rc = (e == "jpg" || e == "jpeg") ? out->saveAsJPEG(outfile, 90)
                                               : out->saveAsPNG(outfile, 8);
    if (rc != 0) {
        done(false, "cannot write " + outfile, 0, 0);
        return;
    }
    done(true, outfile, ow, oh);
}


void EditSession::exportImage(
    const art::engine::remote::ExportRequest &req,
    std::function<void(bool, const Glib::ustring &, int, int)> done)
{
    if (!ipc_) {
        done(false, "no image is open in the editor", 0, 0);
        return;
    }
    if (req.outfile == fname_) {
        done(false, "cannot overwrite the input file: " + req.outfile, 0, 0);
        return;
    }
    if (!req.overwrite && Glib::file_test(req.outfile, Glib::FILE_TEST_EXISTS)) {
        done(false, req.outfile + " already exists (use --overwrite)", 0, 0);
        return;
    }

    // fail before the (long) rendering if the file cannot be written
    const Glib::ustring dir = Glib::path_get_dirname(req.outfile);
    if (!Glib::file_test(dir, Glib::FILE_TEST_IS_DIR)) {
        done(false, "no such directory: " + dir, 0, 0);
        return;
    }

    ExportOptions opts;
    opts.format = req.format;
    opts.jpegQuality = req.quality;
    opts.jpegSubSamp = req.subsampling;
    opts.bits = req.bits;
    opts.isFloat = req.isFloat;
    opts.tiffUncompressed = req.uncompressed;
    opts.fast = req.fast;
    opts.intent = req.intent;
    normalizeExportOptions(opts);

    pp::ProcParams params;
    ipc_->getParams(&params);
    if (!req.profile.empty()) {
        // overrides for this export only: the image and its history are not
        // changed
        if (!pp::FilePartialProfile(nullptr, req.profile, false)
                 .applyTo(params)) {
            done(false, "cannot load the profile: " + req.profile, 0, 0);
            return;
        }
    }
    applyExportProfile(params, opts);

    int fw = req.fastSize, fh = req.fastSize;
    if (opts.fast && req.fastSize <= 0) {
        hooks_.fastExportSize(fw, fh);
    }
    auto job = create_processing_job(fname_, is_raw_, params, opts.fast, fw, fh);
    if (!job) {
        done(false, "impossible to create the processing job", 0, 0);
        return;
    }
    job->setPrintStockAccessPolicy(
        remote::buildPrintStockAccessPolicy(fname_));
    ExportAuditInfo localAudit;
    ExportAuditInfo *audit = req.auditOut ? req.auditOut : &localAudit;
    std::string exportErr;
    int w = 0, h = 0;
    const int rc =
        runExportJob(job, opts, req.outfile, nullptr, w, h, audit, &exportErr);
    if (rc == 1) {
        done(false,
             exportErr.empty() ? ("failure in processing " + fname_)
                               : Glib::ustring(exportErr),
             0, 0);
    } else if (rc != 0) {
        // do not leave a truncated file behind
        g_unlink(req.outfile.c_str());
        done(false,
             exportErr.empty() ? ("failure in saving to " + req.outfile)
                               : Glib::ustring(exportErr),
             0, 0);
    } else {
        if (hooks_.embedParams && hooks_.embedParams()) {
            // the export is done: failing to embed the parameters is not an
            // error of it
            if (params.saveEmbedded(nullptr, req.outfile) != 0) {
                std::cerr << "cannot embed the processing parameters in "
                          << req.outfile << std::endl;
            }
        }
        done(true, req.outfile, w, h);
    }
}


bool EditSession::getFullSize(int &w, int &h)
{
    if (!ipc_) {
        return false;
    }
    w = ipc_->getFullWidth();
    h = ipc_->getFullHeight();
    return true;
}


bool EditSession::getSpotWB(int x, int y, int w, int h,
                            art::engine::remote::SpotWB &out)
{
    if (!ipc_) {
        return false;
    }
    eng::ColorTemp ct;
    ipc_->getSpotWBRect(x, y, w, h, ct);
    out.temperature = ct.getTemp();
    out.tint = ct.getGreen();
    ct.getMultipliers(out.red, out.green, out.blue);
    return true;
}


bool EditSession::sampleSpots(const eng::SpotRequest &req, eng::SpotResult &res,
                              Glib::ustring &err)
{
    if (!ipc_) {
        err = "no image is open in the editor";
        return false;
    }
    res = eng::SpotResult();
    auto *coord = static_cast<eng::ImProcCoordinator *>(ipc_.get());
    switch (coord->sampleSpots(req, res)) {
    case eng::SpotStatus::OK:
        return true;
    case eng::SpotStatus::NOT_READY:
        err = "image is not ready";
        return false;
    case eng::SpotStatus::OUT_OF_FRAME:
    case eng::SpotStatus::FAILED:
    default:
        err = res.error.empty() ? Glib::ustring("cannot sample spots")
                                : Glib::ustring(res.error);
        return false;
    }
}


bool EditSession::stageStats(const eng::StageStatsRequest &req,
                             eng::StageStatsResult &res, Glib::ustring &err)
{
    if (!ipc_) {
        err = "no image is open in the editor";
        return false;
    }
    pp::ProcParams params;
    ipc_->getParams(&params);
    return stageStatsOfFile(fname_, sidecar_, params, req, res, err);
}


bool EditSession::stageStatsOfFile(const Glib::ustring &fname,
                                   const Glib::ustring &sidecar,
                                   const pp::ProcParams &params,
                                   const eng::StageStatsRequest &req,
                                   eng::StageStatsResult &res,
                                   Glib::ustring &err)
{
    if (!req.imagePath.empty()) {
        const Glib::ustring preview_path(req.imagePath);
        const std::string preview_canon =
            canonical_path_for_compare(preview_path);
        if (preview_canon == canonical_path_for_compare(fname) ||
            same_file_identity(preview_path, fname)) {
            err = "cannot overwrite the input file: " + preview_path;
            return false;
        }
        if (!sidecar.empty() &&
            (preview_canon == canonical_path_for_compare(sidecar) ||
             same_file_identity(preview_path, sidecar))) {
            err = "cannot overwrite the sidecar file: " + preview_path;
            return false;
        }
        if (Glib::file_test(preview_path, Glib::FILE_TEST_IS_DIR)) {
            err = preview_path + " is a directory";
            return false;
        }
        if (!req.overwritePreview &&
            (Glib::file_test(preview_path, Glib::FILE_TEST_EXISTS) ||
             Glib::file_test(preview_path, Glib::FILE_TEST_IS_SYMLINK))) {
            err = preview_path + " already exists (use --overwrite)";
            return false;
        }
        const Glib::ustring dir = Glib::path_get_dirname(preview_path);
        if (!Glib::file_test(dir, Glib::FILE_TEST_IS_DIR)) {
            err = "no such directory: " + dir;
            return false;
        }
    }
    int load_err = 0;
    eng::InitialImage *ii =
        eng::InitialImage::load(fname, is_raw_file(fname), &load_err, nullptr);
    if (!ii) {
        err = "cannot load the image: " + fname;
        return false;
    }
    auto *job = eng::ProcessingJob::create(ii, params, false);
    if (!job) {
        ii->decreaseRef();
        err = "impossible to create the processing job";
        return false;
    }
    job->setPrintStockAccessPolicy(
        remote::buildPrintStockAccessPolicy(fname));
    int errorCode = 0;
    const bool ok = eng::stageStats(job, req, res, errorCode);
    eng::ProcessingJob::destroy(job);
    ii->decreaseRef();
    if (!ok) {
        if (!res.error.empty()) {
            err = res.error;
        } else {
            err = "failure in stage statistics: " + fname;
        }
        return false;
    }
    return true;
}


std::vector<art::engine::remote::HistoryEntryInfo> EditSession::getHistoryEntries()
{
    std::vector<art::engine::remote::HistoryEntryInfo> ret;
    for (auto &e : model_.entries()) {
        ret.push_back({e.text, e.value});
    }
    return ret;
}


int EditSession::getHistoryIndex() { return model_.selectedEntry(); }


bool EditSession::selectHistoryIndex(int index)
{
    if (!ipc_ || !model_.selectEntry(index)) {
        return false;
    }
    changeParams(pp::FullPartialProfile(model_.entry(index).params),
                 eng::EvHistoryBrowsed);
    dirty_ = true;
    return true;
}


std::vector<Glib::ustring> EditSession::getSnapshotNames()
{
    std::vector<Glib::ustring> ret;
    for (auto &n : model_.snapshotNames()) {
        ret.push_back(n);
    }
    return ret;
}


int EditSession::getSnapshotIndex() { return model_.activeSnapshot(); }


bool EditSession::activateSnapshot(const Glib::ustring &name)
{
    if (!ipc_ || !model_.activateSnapshot(name.raw())) {
        return false;
    }
    auto params = changeParams(
        pp::FullPartialProfile(model_.snapshot(model_.activeSnapshot()).params),
        eng::EvBookmarkSelected);
    record(params, eng::EvBookmarkSelected, name);
    dirty_ = true;
    return true;
}


bool EditSession::addSnapshot(const Glib::ustring &name,
                              const pp::ProcParams &params, Glib::ustring &err)
{
    std::string e;
    if (!model_.addSnapshot(name.raw(), params, e)) {
        err = e;
        return false;
    }
    dirty_ = true;
    return true;
}


bool EditSession::removeSnapshot(const Glib::ustring &name, Glib::ustring &err)
{
    const bool was_active = model_.findSnapshot(name.raw()) >= 0 &&
                            model_.findSnapshot(name.raw()) ==
                                model_.activeSnapshot();
    std::string e;
    if (!model_.removeSnapshot(name.raw(), e)) {
        err = e;
        return false;
    }
    if (was_active && model_.selectedEntry() >= 0) {
        // back to the last history entry (as the delete button does)
        changeParams(
            pp::FullPartialProfile(model_.entry(model_.selectedEntry()).params),
            eng::EvHistoryBrowsed);
    }
    dirty_ = true;
    return true;
}


bool EditSession::overwriteSnapshot(const Glib::ustring &name,
                                    const pp::ProcParams &params,
                                    Glib::ustring &err)
{
    std::string e;
    if (!model_.overwriteSnapshot(name.raw(), params, e)) {
        err = e;
        return false;
    }
    dirty_ = true;
    return true;
}

}} // namespace art::engine
