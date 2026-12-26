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
#include <cmath>
#include <cstdlib>
#include <iomanip>
#include <sstream>

#include "filmnegative.h"

#include "eventmapper.h"
#include "options.h"
#include "rtimage.h"

#include "../engine/procparams.h"

namespace art { namespace gui {
using namespace utils;

namespace {

Glib::ustring formatMatrix(const std::array<double, 9> &m)
{
    std::ostringstream os;
    os.imbue(std::locale::classic());
    os.setf(std::ios::fixed);
    os.precision(4);
    for (int i = 0; i < 9; ++i) {
        if (i) {
            os << ';';
        }
        os << m[i];
    }
    return os.str();
}

bool parseMatrix(const Glib::ustring &text, std::array<double, 9> &m,
                 double maxAbs = 10.0)
{
    std::array<double, 9> parsed = m;
    int n = 0;
    std::string token;
    const std::string raw = text.raw();
    for (size_t i = 0; i <= raw.size(); ++i) {
        const char c = i < raw.size() ? raw[i] : ';';
        if (c == ';' || c == ',' || c == ' ' || c == '\t') {
            if (token.empty()) {
                continue;
            }
            if (n >= 9) {
                return false;
            }
            char *end = nullptr;
            parsed[n] = std::strtod(token.c_str(), &end);
            if (end == token.c_str() || *end != '\0' ||
                !std::isfinite(parsed[n]) || std::fabs(parsed[n]) > maxAbs) {
                return false;
            }
            ++n;
            token.clear();
        } else {
            token += c;
        }
    }
    if (n != 9) {
        return false;
    }
    m = parsed;
    return true;
}

Adjuster *createAdjuster(AdjusterListener *listener,
                         const Glib::ustring &label, double minV,
                         double maxV, double step, double defaultVal)
{
    Adjuster *const adj =
        Gtk::manage(new Adjuster(label, minV, maxV, step, defaultVal));
    adj->setAdjusterListener(listener);
    adj->delay = std::max(options.adjusterMinDelay, options.adjusterMaxDelay);
    adj->show();
    return adj;
}

Adjuster *createLogAdjuster(AdjusterListener *listener,
                            const Glib::ustring &label, double minV,
                            double maxV, double step, double defaultVal,
                            double pivot)
{
    Adjuster *const adj =
        createAdjuster(listener, label, minV, maxV, step, defaultVal);
    adj->setLogScale(100, pivot, true);
    return adj;
}

Glib::ustring profilesKey(const art::engine::procparams::ProcParams *pp)
{
    return pp->icm.inputProfile + "\n" + pp->icm.workingProfile;
}

} // namespace

FilmNegative::FilmNegative()
    : FoldableToolPanel(this, "filmnegative", M("TP_FILMNEGATIVE_LABEL"), false,
                        true, true),
      evFilmNegativeEnabled(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_ENABLED")),
      evFilmNegativeColorSpace(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_COLORSPACE")),
      evFilmNegativeFilmType(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_FILMTYPE")),
      evFilmNegativeBlackMode(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_BLACKMODE")),
      evFilmNegativeFitBase(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_FITBASE")),
      evFilmNegativeDensity(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_DENSITY")),
      evFilmNegativeCineon(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_CINEON")),
      evFilmNegativeMatrix(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_MATRIX")),
      evFilmNegativeColorMatrix(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_COLOR_MATRIX")),
      evFilmNegativeCalibrationNote(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_CALIBRATION_NOTE")),
      evFilmNegativeFlare(ProcEventMapper::getInstance()->newEvent(
          art::engine::ALLNORAW, "HISTORY_MSG_FILMNEGATIVE_FLARE")),
      fnp(nullptr),
      filmType(Gtk::manage(new MyComboBoxText())), filmTypeGrid(nullptr),
      blackMode(Gtk::manage(new MyComboBoxText())), blackModeGrid(nullptr),
      colorSpace(Gtk::manage(new MyComboBoxText())), csGrid(nullptr),
      inputGamma(createAdjuster(this, M("TP_FILMNEGATIVE_INPUT_GAMMA"), 0.5,
                                2.8, 0.01, 1.0)),
      flareR(createAdjuster(this, M("TP_FILMNEGATIVE_FLARE_R"), 0.0, 0.5,
                            0.0001, 0.0)),
      flareG(createAdjuster(this, M("TP_FILMNEGATIVE_FLARE_G"), 0.0, 0.5,
                            0.0001, 0.0)),
      flareB(createAdjuster(this, M("TP_FILMNEGATIVE_FLARE_B"), 0.0, 0.5,
                            0.0001, 0.0)),
      vignettingWarning(Gtk::manage(new Gtk::Label(
          M("TP_FILMNEGATIVE_WARN_MANUAL_VIGNETTING")))),
      vignettingActive(false),
      cineonReferenceWhite(createLogAdjuster(
          this, M("TP_FILMNEGATIVE_CINEON_REFWHITE"), 0.001, 1000.0, 0.001,
          0.9, 1.0)),
      matrixPreset(Gtk::manage(new MyComboBoxText())), matrixPresetGrid(nullptr),
      matrixCustomNote(Gtk::manage(
          new Gtk::Label(M("TP_FILMNEGATIVE_MATRIX_CUSTOM_NOTE")))),
      matrixCoeffs(Gtk::manage(new Gtk::Entry())),
      colorMatrixCoeffs(Gtk::manage(new Gtk::Entry())),
      calibrationNote(Gtk::manage(new Gtk::Entry())),
      inputGammaEdited(false), namiEdited{}, flareEdited{},
      cineonRefWhiteEdited(false),
      storedMatrix(
          art::engine::procparams::FilmNegativeParams::identityMatrix()),
      storedColorMatrix(
          art::engine::procparams::FilmNegativeParams::identityMatrix()),
      captureMatrixBasis(false), suppressMatrixEdit(false)
{
    EvToolReset.set_action(art::engine::ALLNORAW);

    filmType->append(M("TP_FILMNEGATIVE_FILMTYPE_NEGATIVE"));
    filmType->append(M("TP_FILMNEGATIVE_FILMTYPE_REVERSAL"));
    setExpandAlignProperties(filmType, true, false, Gtk::ALIGN_FILL,
                             Gtk::ALIGN_CENTER);

    filmTypeGrid = Gtk::manage(new Gtk::Grid());
    Gtk::Label *filmTypeLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_FILMTYPE")));
    filmTypeGrid->attach(*filmTypeLabel, 0, 0, 1, 1);
    filmTypeGrid->attach(*filmType, 1, 0, 1, 1);
    pack_start(*filmTypeGrid);

    filmType->set_active((int)FilmType::NEGATIVE);
    filmType->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::filmTypeChanged));
    filmType->show();

    blackMode->append(M("TP_FILMNEGATIVE_BLACKMODE_OPEN_LINEAR"));
    blackMode->append(M("TP_FILMNEGATIVE_BLACKMODE_LUMINANCE_BLACK"));
    blackMode->append(M("TP_FILMNEGATIVE_BLACKMODE_CINEON_CHANNEL"));
    setExpandAlignProperties(blackMode, true, false, Gtk::ALIGN_FILL,
                             Gtk::ALIGN_CENTER);

    blackModeGrid = Gtk::manage(new Gtk::Grid());
    Gtk::Label *blackModeLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_BLACKMODE")));
    blackModeGrid->attach(*blackModeLabel, 0, 0, 1, 1);
    blackModeGrid->attach(*blackMode, 1, 0, 1, 1);
    pack_start(*blackModeGrid);

    blackMode->set_active((int)BlackMode::OPEN_LINEAR);
    blackMode->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::blackModeChanged));
    blackMode->show();

    colorSpace->append(M("TP_FILMNEGATIVE_COLORSPACE_INPUT"));
    colorSpace->append(M("TP_FILMNEGATIVE_COLORSPACE_WORKING"));
    setExpandAlignProperties(colorSpace, true, false, Gtk::ALIGN_FILL,
                             Gtk::ALIGN_CENTER);
    colorSpace->set_tooltip_markup(M("TP_FILMNEGATIVE_COLORSPACE_TOOLTIP"));

    csGrid = Gtk::manage(new Gtk::Grid());
    Gtk::Label *csLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_COLORSPACE")));
    csGrid->attach(*csLabel, 0, 0, 1, 1);
    csGrid->attach(*colorSpace, 1, 0, 1, 1);
    pack_start(*csGrid);

    colorSpace->set_active((int)ColorSpace::WORKING);
    colorSpace->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::colorSpaceChanged));
    colorSpace->show();

    pack_start(*inputGamma, Gtk::PACK_SHRINK, 0);
    const char *const namiLabels[] = {
        "TP_FILMNEGATIVE_NAMI_INPUT_GAIN", "TP_FILMNEGATIVE_NAMI_MASTER_GAIN",
        "TP_FILMNEGATIVE_NAMI_MASTER_SHIFT", "TP_FILMNEGATIVE_NAMI_BLACK_R",
        "TP_FILMNEGATIVE_NAMI_BLACK_G", "TP_FILMNEGATIVE_NAMI_BLACK_B",
        "TP_FILMNEGATIVE_NAMI_GAIN_R", "TP_FILMNEGATIVE_NAMI_GAIN_G",
        "TP_FILMNEGATIVE_NAMI_GAIN_B", "TP_FILMNEGATIVE_NAMI_SHIFT_R",
        "TP_FILMNEGATIVE_NAMI_SHIFT_G", "TP_FILMNEGATIVE_NAMI_SHIFT_B"};
    for (int i = 0; i < 12; ++i) {
        const double lo =
            i == 0 ? 0.0 : (i == 1 || (i >= 3 && i <= 5) ? -0.5 : -1.0);
        const double hi = i == 0 ? 2.0 : -lo;
        namicolorAdjusters[i] =
            createAdjuster(this, M(namiLabels[i]), lo, hi, 0.001,
                           i == 0 ? 1.0 : 0.0);
        pack_start(*namicolorAdjusters[i], Gtk::PACK_SHRINK, 0);
    }
    namicolorFitBase = Gtk::manage(new MyComboBoxText());
    namicolorFitBase->append(M("TP_FILMNEGATIVE_NAMI_FIT_OFF"));
    namicolorFitBase->append(M("TP_FILMNEGATIVE_NAMI_FIT_ON"));
    namicolorFitBase->set_active(0);
    namicolorFitBase->set_tooltip_text(M("TP_FILMNEGATIVE_NAMI_FIT_TOOLTIP"));
    pack_start(*namicolorFitBase, Gtk::PACK_SHRINK, 0);
    namicolorFitBase->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::namicolorFitBaseChanged));

    for (Adjuster *a : {flareR, flareG, flareB}) {
        a->set_tooltip_text(M("TP_FILMNEGATIVE_FLARE_TOOLTIP"));
        a->setIncrements(0.0001, 0.001);
        pack_start(*a, Gtk::PACK_SHRINK, 0);
    }
    vignettingWarning->set_line_wrap(true);
    vignettingWarning->set_xalign(0.f);
    vignettingWarning->set_no_show_all(true);
    vignettingWarning->hide();
    pack_start(*vignettingWarning, Gtk::PACK_SHRINK, 0);

    cineonReferenceWhite->set_tooltip_text(
        M("TP_FILMNEGATIVE_CINEON_REFWHITE_TOOLTIP"));
    pack_start(*cineonReferenceWhite, Gtk::PACK_SHRINK, 0);

    matrixPreset->append(M("TP_FILMNEGATIVE_MATRIX_IDENTITY"));
    matrixPreset->append(M("TP_FILMNEGATIVE_MATRIX_STATUS_M"));
    matrixPreset->append(M("TP_FILMNEGATIVE_MATRIX_CUSTOM"));
    matrixPreset->set_tooltip_markup(M("TP_FILMNEGATIVE_MATRIX_PRESET_TOOLTIP"));
    setExpandAlignProperties(matrixPreset, true, false, Gtk::ALIGN_FILL,
                             Gtk::ALIGN_CENTER);
    matrixPresetGrid = Gtk::manage(new Gtk::Grid());
    Gtk::Label *matrixLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_MATRIX_PRESET")));
    matrixPresetGrid->attach(*matrixLabel, 0, 0, 1, 1);
    matrixPresetGrid->attach(*matrixPreset, 1, 0, 1, 1);
    pack_start(*matrixPresetGrid);
    matrixPreset->set_active(0);
    matrixPreset->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::matrixPresetChanged));
    matrixPreset->show();

    matrixCustomNote->set_line_wrap(true);
    matrixCustomNote->set_max_width_chars(40);
    matrixCustomNote->set_halign(Gtk::ALIGN_START);
    pack_start(*matrixCustomNote, Gtk::PACK_SHRINK, 0);

    matrixCoeffs->set_tooltip_text(M("TP_FILMNEGATIVE_MATRIX_CUSTOM_NOTE"));
    pack_start(*matrixCoeffs, Gtk::PACK_SHRINK, 0);
    matrixCoeffs->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::matrixEdited));

    Gtk::Label *colorMatrixLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_COLOR_MATRIX")));
    colorMatrixLabel->set_halign(Gtk::ALIGN_START);
    pack_start(*colorMatrixLabel, Gtk::PACK_SHRINK, 0);
    colorMatrixCoeffs->set_tooltip_text(
        M("TP_FILMNEGATIVE_COLOR_MATRIX_TOOLTIP"));
    colorMatrixCoeffs->set_text(formatMatrix(storedColorMatrix));
    pack_start(*colorMatrixCoeffs, Gtk::PACK_SHRINK, 0);
    colorMatrixCoeffs->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::colorMatrixEdited));

    Gtk::Label *noteLabel =
        Gtk::manage(new Gtk::Label(M("TP_FILMNEGATIVE_CALIBRATION_NOTE")));
    noteLabel->set_halign(Gtk::ALIGN_START);
    pack_start(*noteLabel, Gtk::PACK_SHRINK, 0);
    calibrationNote->signal_changed().connect(
        sigc::mem_fun(*this, &FilmNegative::calibrationNoteEdited));
    pack_start(*calibrationNote, Gtk::PACK_SHRINK, 0);
    applyMatrixPresetDisplay();
}

FilmNegative::~FilmNegative() = default;

void FilmNegative::read(const art::engine::procparams::ProcParams *pp)
{
    disableListener();

    setEnabled(pp->filmNegative.enabled);
    stored_params = pp->filmNegative;
    inputGammaEdited = false;
    namiEdited.fill(false);
    flareEdited.fill(false);
    cineonRefWhiteEdited = false;

    filmType->set_active(CLAMP((int)pp->filmNegative.filmType, 0, 1));
    blackMode->set_active(CLAMP((int)pp->filmNegative.blackMode, 0, 2));
    colorSpace->set_active(CLAMP((int)pp->filmNegative.colorSpace, 0, 1));

    inputGamma->setValue(pp->filmNegative.inputGamma);
    const auto &nami = pp->filmNegative;
    namicolorAdjusters[0]->setValue(nami.namicolorInputGain);
    namicolorAdjusters[1]->setValue(nami.namicolorMasterGain);
    namicolorAdjusters[2]->setValue(nami.namicolorMasterShift);
    for (int i = 0; i < 3; ++i) {
        namicolorAdjusters[3 + i]->setValue(nami.namicolorBlack[i]);
        namicolorAdjusters[6 + i]->setValue(nami.namicolorGain[i]);
        namicolorAdjusters[9 + i]->setValue(nami.namicolorShift[i]);
    }
    namicolorFitBase->set_active(nami.namicolorFitBase ? 1 : 0);
    flareR->setValue(pp->filmNegative.flare[0]);
    flareG->setValue(pp->filmNegative.flare[1]);
    flareB->setValue(pp->filmNegative.flare[2]);
    cineonReferenceWhite->setValue(pp->filmNegative.cineonReferenceWhite);
    boundProfiles = profilesKey(pp);

    storedMatrix = pp->filmNegative.matrix;
    storedColorMatrix = pp->filmNegative.colorMatrix;
    storedHDCurve = pp->filmNegative.hdCurve;
    matrixBasis = pp->filmNegative.matrixBasis;
    suppressMatrixEdit = true;
    colorMatrixCoeffs->unset_icon(Gtk::ENTRY_ICON_SECONDARY);
    colorMatrixCoeffs->set_text(formatMatrix(storedColorMatrix));
    calibrationNote->set_text(pp->filmNegative.calibrationNote);
    matrixPreset->set_active(CLAMP((int)pp->filmNegative.matrixPreset, 0, 2));
    suppressMatrixEdit = false;
    // set_active does not emit when the row is unchanged (Custom -> Custom)
    applyMatrixPresetDisplay();
    captureMatrixBasis = false;

    enableListener();
}

void FilmNegative::write(art::engine::procparams::ProcParams *pp)
{
    pp->filmNegative.filmType =
        FilmType(CLAMP(filmType->get_active_row_number(), 0, 1));
    pp->filmNegative.blackMode =
        BlackMode(CLAMP(blackMode->get_active_row_number(), 0, 2));
    pp->filmNegative.colorSpace =
        art::engine::procparams::FilmNegativeParams::ColorSpace(
            CLAMP(colorSpace->get_active_row_number(), 0, 1));

    pp->filmNegative.inputGamma =
        inputGammaEdited ? inputGamma->getValue() : stored_params.inputGamma;
    pp->filmNegative.namicolorInputGain =
        namiEdited[0] ? namicolorAdjusters[0]->getValue()
                      : stored_params.namicolorInputGain;
    pp->filmNegative.namicolorMasterGain =
        namiEdited[1] ? namicolorAdjusters[1]->getValue()
                      : stored_params.namicolorMasterGain;
    pp->filmNegative.namicolorMasterShift =
        namiEdited[2] ? namicolorAdjusters[2]->getValue()
                      : stored_params.namicolorMasterShift;
    for (int i = 0; i < 3; ++i) {
        pp->filmNegative.namicolorBlack[i] =
            namiEdited[3 + i] ? namicolorAdjusters[3 + i]->getValue()
                              : stored_params.namicolorBlack[i];
        pp->filmNegative.namicolorGain[i] =
            namiEdited[6 + i] ? namicolorAdjusters[6 + i]->getValue()
                              : stored_params.namicolorGain[i];
        pp->filmNegative.namicolorShift[i] =
            namiEdited[9 + i] ? namicolorAdjusters[9 + i]->getValue()
                              : stored_params.namicolorShift[i];
    }
    pp->filmNegative.namicolorFitBase =
        namicolorFitBase->get_active_row_number() == 1;
    // Hidden fields (no widget): preserve loaded values across write() and
    // restore them via toolReset().
    pp->filmNegative.transmissionFloor = stored_params.transmissionFloor;
    pp->filmNegative.namicolorFitBaseAnchor =
        stored_params.namicolorFitBaseAnchor;
    pp->filmNegative.flare[0] =
        flareEdited[0] ? flareR->getValue() : stored_params.flare[0];
    pp->filmNegative.flare[1] =
        flareEdited[1] ? flareG->getValue() : stored_params.flare[1];
    pp->filmNegative.flare[2] =
        flareEdited[2] ? flareB->getValue() : stored_params.flare[2];

    pp->filmNegative.cineonReferenceWhite =
        cineonRefWhiteEdited ? cineonReferenceWhite->getValue()
                             : stored_params.cineonReferenceWhite;
    pp->filmNegative.matrixPreset =
        art::engine::procparams::FilmNegativeParams::MatrixPreset(
            CLAMP(matrixPreset->get_active_row_number(), 0, 2));
    pp->filmNegative.matrix = storedMatrix;
    pp->filmNegative.colorMatrix = storedColorMatrix;
    pp->filmNegative.hdCurve = storedHDCurve;
    if (pp->filmNegative.matrixPreset !=
            art::engine::procparams::FilmNegativeParams::IDENTITY &&
        (captureMatrixBasis || matrixBasis.empty())) {
        const Glib::ustring source =
            fnp ? fnp->getFilmNegativeSourceId() : Glib::ustring("Unknown");
        matrixBasis =
            art::engine::procparams::FilmNegativeParams::makeMatrixBasis(
                pp->filmNegative.colorSpace, pp->icm,
                pp->filmNegative.inputGamma, source);
        captureMatrixBasis = false;
    }
    pp->filmNegative.matrixBasis = matrixBasis;
    pp->filmNegative.calibrationNote = calibrationNote->get_text();

    pp->filmNegative.enabled = getEnabled();
}

void FilmNegative::setDefaults(
    const art::engine::procparams::ProcParams *defParams)
{
    disableListener();

    filmType->set_active((int)defParams->filmNegative.filmType);
    blackMode->set_active((int)defParams->filmNegative.blackMode);
    colorSpace->set_active((int)defParams->filmNegative.colorSpace);

    inputGamma->setDefault(defParams->filmNegative.inputGamma);
    inputGamma->setValue(defParams->filmNegative.inputGamma);
    const auto &nami = defParams->filmNegative;
    namicolorAdjusters[0]->setDefault(nami.namicolorInputGain);
    namicolorAdjusters[0]->setValue(nami.namicolorInputGain);
    namicolorAdjusters[1]->setDefault(nami.namicolorMasterGain);
    namicolorAdjusters[1]->setValue(nami.namicolorMasterGain);
    namicolorAdjusters[2]->setDefault(nami.namicolorMasterShift);
    namicolorAdjusters[2]->setValue(nami.namicolorMasterShift);
    for (int i = 0; i < 3; ++i) {
        namicolorAdjusters[3 + i]->setValue(nami.namicolorBlack[i]);
        namicolorAdjusters[6 + i]->setValue(nami.namicolorGain[i]);
        namicolorAdjusters[9 + i]->setValue(nami.namicolorShift[i]);
        namicolorAdjusters[3 + i]->setDefault(nami.namicolorBlack[i]);
        namicolorAdjusters[6 + i]->setDefault(nami.namicolorGain[i]);
        namicolorAdjusters[9 + i]->setDefault(nami.namicolorShift[i]);
    }
    namicolorFitBase->set_active(nami.namicolorFitBase ? 1 : 0);
    flareR->setValue(defParams->filmNegative.flare[0]);
    flareG->setValue(defParams->filmNegative.flare[1]);
    flareB->setValue(defParams->filmNegative.flare[2]);
    flareR->setDefault(defParams->filmNegative.flare[0]);
    flareG->setDefault(defParams->filmNegative.flare[1]);
    flareB->setDefault(defParams->filmNegative.flare[2]);
    cineonReferenceWhite->setDefault(
        defParams->filmNegative.cineonReferenceWhite);
    cineonReferenceWhite->setValue(defParams->filmNegative.cineonReferenceWhite);
    storedMatrix = defParams->filmNegative.matrix;
    storedColorMatrix = defParams->filmNegative.colorMatrix;
    storedHDCurve = defParams->filmNegative.hdCurve;
    matrixBasis = defParams->filmNegative.matrixBasis;
    suppressMatrixEdit = true;
    colorMatrixCoeffs->set_text(formatMatrix(storedColorMatrix));
    suppressMatrixEdit = false;

    initial_params = defParams->filmNegative;
    stored_params = defParams->filmNegative;
    inputGammaEdited = false;
    namiEdited.fill(false);
    flareEdited.fill(false);
    cineonRefWhiteEdited = false;
    enableListener();
}

void FilmNegative::adjusterChanged(Adjuster *a, double newval)
{
    for (size_t i = 0; i < namicolorAdjusters.size(); ++i) {
        if (a == namicolorAdjusters[i]) {
            namiEdited[i] = true;
            break;
        }
    }
    if (a == inputGamma) {
        inputGammaEdited = true;
    } else if (a == flareR) {
        flareEdited[0] = true;
    } else if (a == flareG) {
        flareEdited[1] = true;
    } else if (a == flareB) {
        flareEdited[2] = true;
    } else if (a == cineonReferenceWhite) {
        cineonRefWhiteEdited = true;
    }
    if (listener && a == inputGamma &&
        matrixPreset->get_active_row_number() != 0) {
        // the matrix basis encodes the input gamma
        captureMatrixBasis = true;
    }
    if (listener && getEnabled()) {
        for (Adjuster *control : namicolorAdjusters) {
            if (a == control) {
                listener->panelChanged(evFilmNegativeDensity,
                                       Glib::ustring::compose("%1", newval));
                return;
            }
        }
        if (a == flareR || a == flareG || a == flareB) {
            listener->panelChanged(
                evFilmNegativeFlare,
                Glib::ustring::compose("R=%1 G=%2 B=%3", flareR->getValue(),
                                       flareG->getValue(),
                                       flareB->getValue()));
        } else if (a == cineonReferenceWhite) {
            listener->panelChanged(
                evFilmNegativeCineon,
                Glib::ustring::compose("%1", cineonReferenceWhite->getValue()));
        } else if (a == inputGamma) {
            listener->panelChanged(
                evFilmNegativeDensity,
                Glib::ustring::compose("IG=%1", inputGamma->getValue()));
        }
    }
}

void FilmNegative::applyMatrixPresetDisplay()
{
    using Params = art::engine::procparams::FilmNegativeParams;
    const int row = CLAMP(matrixPreset->get_active_row_number(), 0, 2);
    std::array<double, 9> shown = Params::identityMatrix();
    bool editable = false;
    if (row == (int)Params::STATUS_M_REFERENCE) {
        shown = Params::statusMReferenceMatrix();
    } else if (row == (int)Params::CUSTOM) {
        shown = storedMatrix;
        editable = true;
    }
    suppressMatrixEdit = true;
    matrixCoeffs->unset_icon(Gtk::ENTRY_ICON_SECONDARY);
    matrixCoeffs->set_text(formatMatrix(shown));
    matrixCoeffs->set_sensitive(editable);
    suppressMatrixEdit = false;
}

void FilmNegative::matrixPresetChanged()
{
    applyMatrixPresetDisplay();
    if (listener && matrixPreset->get_active_row_number() != 0) {
        captureMatrixBasis = true;
    }
    if (listener && getEnabled()) {
        listener->panelChanged(evFilmNegativeMatrix,
                               matrixPreset->get_active_text());
    }
}

void FilmNegative::matrixEdited()
{
    if (suppressMatrixEdit || !listener) {
        return;
    }
    if (matrixPreset->get_active_row_number() != 2) {
        return;
    }
    std::array<double, 9> edited = storedMatrix;
    if (!parseMatrix(matrixCoeffs->get_text(), edited)) {
        matrixCoeffs->set_icon_from_icon_name("dialog-warning",
                                              Gtk::ENTRY_ICON_SECONDARY);
        matrixCoeffs->set_icon_tooltip_text(M("TP_FILMNEGATIVE_MATRIX_INVALID"),
                                            Gtk::ENTRY_ICON_SECONDARY);
        return;
    }
    matrixCoeffs->unset_icon(Gtk::ENTRY_ICON_SECONDARY);
    storedMatrix = edited;
    if (getEnabled()) {
        listener->panelChanged(evFilmNegativeMatrix, matrixCoeffs->get_text());
    }
}

void FilmNegative::colorMatrixEdited()
{
    if (suppressMatrixEdit || !listener) {
        return;
    }
    std::array<double, 9> edited = storedColorMatrix;
    if (!parseMatrix(colorMatrixCoeffs->get_text(), edited, 100.0)) {
        colorMatrixCoeffs->set_icon_from_icon_name("dialog-warning",
                                                   Gtk::ENTRY_ICON_SECONDARY);
        colorMatrixCoeffs->set_icon_tooltip_text(
            M("TP_FILMNEGATIVE_COLOR_MATRIX_INVALID"),
            Gtk::ENTRY_ICON_SECONDARY);
        return;
    }
    colorMatrixCoeffs->unset_icon(Gtk::ENTRY_ICON_SECONDARY);
    storedColorMatrix = edited;
    if (getEnabled()) {
        listener->panelChanged(evFilmNegativeColorMatrix,
                               colorMatrixCoeffs->get_text());
    }
}

void FilmNegative::calibrationNoteEdited()
{
    if (suppressMatrixEdit || !listener || !getEnabled()) {
        return;
    }
    listener->panelChanged(evFilmNegativeCalibrationNote,
                           calibrationNote->get_text());
}

void FilmNegative::filmTypeChanged()
{
    if (listener && getEnabled()) {
        listener->panelChanged(evFilmNegativeFilmType,
                               filmType->get_active_text());
    }
}

void FilmNegative::blackModeChanged()
{
    if (listener && getEnabled()) {
        listener->panelChanged(evFilmNegativeBlackMode,
                               blackMode->get_active_text());
    }
}

void FilmNegative::syncBindings(art::engine::procparams::ProcParams *pp)
{
    // The manual Vignetting Correction acts on the inverted positive; warn
    // here because this hook runs after every panel has written pp.
    {
        const bool active = pp->filmNegative.enabled &&
                            pp->vignetting.enabled && pp->vignetting.amount != 0;
        if (active != vignettingActive) {
            vignettingActive = active;
            vignettingWarning->set_visible(active);
        }
    }
    const Glib::ustring key = profilesKey(pp);
    if (key == boundProfiles) {
        return;
    }
    boundProfiles = key;

    // Only rebind bases that exist: an empty or never-captured basis keeps
    // its current meaning (the engine reports it).
    auto &fn = pp->filmNegative;
    if (fn.matrixPreset !=
            art::engine::procparams::FilmNegativeParams::IDENTITY &&
        !matrixBasis.empty()) {
        const Glib::ustring source =
            fnp ? fnp->getFilmNegativeSourceId() : Glib::ustring("Unknown");
        matrixBasis =
            art::engine::procparams::FilmNegativeParams::makeMatrixBasis(
                fn.colorSpace, pp->icm, fn.inputGamma, source);
        fn.matrixBasis = matrixBasis;
    }
}

void FilmNegative::namicolorFitBaseChanged()
{
    if (listener && getEnabled()) {
        listener->panelChanged(evFilmNegativeFitBase,
                               namicolorFitBase->get_active_text());
    }
}

void FilmNegative::enabledChanged()
{
    if (listener) {
        if (get_inconsistent()) {
            listener->panelChanged(evFilmNegativeEnabled,
                                   M("GENERAL_UNCHANGED"));
        } else if (getEnabled()) {
            listener->panelChanged(evFilmNegativeEnabled, M("GENERAL_ENABLED"));
        } else {
            listener->panelChanged(evFilmNegativeEnabled,
                                   M("GENERAL_DISABLED"));
        }
    }
}

void FilmNegative::colorSpaceChanged()
{
    if (listener) {
        // the basis encodes the colour space (and its profile)
        if (matrixPreset->get_active_row_number() != 0) {
            captureMatrixBasis = true;
        }
    }
    if (listener && getEnabled()) {
        listener->panelChanged(evFilmNegativeColorSpace,
                               colorSpace->get_active_text());
    }
}

void FilmNegative::setFilmNegProvider(FilmNegProvider *provider)
{
    fnp = provider;
}

void FilmNegative::toolReset(bool to_initial)
{
    art::engine::procparams::ProcParams pp;
    if (to_initial) {
        pp.filmNegative = initial_params;
    }
    pp.filmNegative.enabled = getEnabled();
    read(&pp);
}

void FilmNegative::registerShortcuts(ToolShortcutsManager *mgr)
{
    (void)mgr;
}

} } // namespace art::gui
