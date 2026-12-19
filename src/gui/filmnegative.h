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
#pragma once

#include <array>
#include <vector>

#include <gtkmm.h>

#include "adjuster.h"
#include "guiutils.h"
#include "toolpanel.h"

namespace art { namespace gui {

namespace {
using ColorSpace = art::engine::procparams::FilmNegativeParams::ColorSpace;
using FilmType = art::engine::procparams::FilmNegativeParams::FilmType;
using BlackMode = art::engine::procparams::FilmNegativeParams::BlackMode;
} // namespace

class FilmNegProvider {
public:
    virtual ~FilmNegProvider() = default;

    virtual Glib::ustring getFilmNegativeSourceId() const
    {
        return "Unknown";
    }
};

class FilmNegative final: public ToolParamBlock,
                          public AdjusterListener,
                          public FoldableToolPanel {
public:
    FilmNegative();
    ~FilmNegative() override;

    void read(const art::engine::procparams::ProcParams *pp) override;
    void write(art::engine::procparams::ProcParams *pp) override;
    // Rebinds MatrixBasis when the colour management profiles
    // changed since read(). Call after every panel has written pp, since the
    // ICM panel may write after this one.
    void syncBindings(art::engine::procparams::ProcParams *pp);
    void
    setDefaults(const art::engine::procparams::ProcParams *defParams) override;
    void toolReset(bool to_initial) override;

    void adjusterChanged(Adjuster *a, double newval) override;
    void registerShortcuts(ToolShortcutsManager *mgr) override;
    void enabledChanged() override;
    void colorSpaceChanged();
    void filmTypeChanged();
    void blackModeChanged();
    void matrixPresetChanged();
    void matrixEdited();
    void colorMatrixEdited();
    void calibrationNoteEdited();
    void applyMatrixPresetDisplay();
    void namicolorFitBaseChanged();

    void setFilmNegProvider(FilmNegProvider *provider);

private:
    const art::engine::ProcEvent evFilmNegativeEnabled;
    const art::engine::ProcEvent evFilmNegativeColorSpace;
    const art::engine::ProcEvent evFilmNegativeFilmType;
    const art::engine::ProcEvent evFilmNegativeBlackMode;
    const art::engine::ProcEvent evFilmNegativeFitBase;
    const art::engine::ProcEvent evFilmNegativeDensity;
    const art::engine::ProcEvent evFilmNegativeCineon;
    const art::engine::ProcEvent evFilmNegativeMatrix;
    const art::engine::ProcEvent evFilmNegativeColorMatrix;
    const art::engine::ProcEvent evFilmNegativeCalibrationNote;
    const art::engine::ProcEvent evFilmNegativeFlare;

    FilmNegProvider *fnp;
    MyComboBoxText *const filmType;
    Gtk::Grid *filmTypeGrid;

    MyComboBoxText *const blackMode;
    Gtk::Grid *blackModeGrid;

    MyComboBoxText *const colorSpace;
    Gtk::Grid *csGrid;

    Adjuster *const inputGamma;
    std::array<Adjuster *, 12> namicolorAdjusters;
    MyComboBoxText *namicolorFitBase;
    Adjuster *const flareR;
    Adjuster *const flareG;
    Adjuster *const flareB;
    Gtk::Label *const vignettingWarning;
    bool vignettingActive;

    Adjuster *const cineonReferenceWhite;
    MyComboBoxText *const matrixPreset;
    Gtk::Grid *matrixPresetGrid;
    Gtk::Label *const matrixCustomNote;
    Gtk::Entry *const matrixCoeffs;
    Gtk::Entry *const colorMatrixCoeffs;
    Gtk::Entry *const calibrationNote;
    // inputProfile + "\n" + workingProfile as of read() or the last rebind
    Glib::ustring boundProfiles;

    art::engine::procparams::FilmNegativeParams initial_params;
    art::engine::procparams::FilmNegativeParams stored_params;
    bool inputGammaEdited;
    std::array<bool, 12> namiEdited;
    std::array<bool, 3> flareEdited;
    bool cineonRefWhiteEdited;
    std::array<double, 9> storedMatrix;
    std::array<double, 9> storedColorMatrix;
    std::array<std::vector<double>, 3> storedHDCurve;
    Glib::ustring matrixBasis;
    bool captureMatrixBasis;
    bool suppressMatrixEdit;
};

} } // namespace art::gui
