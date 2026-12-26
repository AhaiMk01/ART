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

#include "../engine/ipprintprojection.h"
#include "adjuster.h"
#include "guiutils.h"
#include "toolpanel.h"
#include <gtkmm.h>

namespace art { namespace gui {

class PrintProjection: public ToolParamBlock,
                       public AdjusterListener,
                       public FoldableToolPanel {
public:
    PrintProjection();

    void read(const art::engine::procparams::ProcParams *pp) override;
    void write(art::engine::procparams::ProcParams *pp) override;
    void
    setDefaults(const art::engine::procparams::ProcParams *defParams) override;
    void trimValues(art::engine::procparams::ProcParams *pp) override;

    void adjusterChanged(Adjuster *a, double newval) override;
    void adjusterAutoToggled(Adjuster *a, bool newval) override;
    void enabledChanged() override;
    void toolReset(bool to_initial) override;

    void updateBypassBanner(const art::engine::procparams::ProcParams *pp);
    void setAccessPolicy(const art::engine::PrintStockAccessPolicy &policy);
    void clearAccessPolicy();
    bool consumeInteractiveStockPick();

private:
    void onTargetChanged();
    void onViewChanged();
    void onStockFileChanged();
    void updateSensitivityAndInfo(
        bool allowCustomFileAccess,
        art::engine::procparams::PrintProjectionParams::View desiredView);
    void rebuildViewCombo(
        art::engine::procparams::PrintProjectionParams::View desiredView);

    art::engine::procparams::PrintProjectionParams::Target currentTarget() const;
    art::engine::procparams::PrintProjectionParams::View currentView() const;
    void setTargetCombo(art::engine::procparams::PrintProjectionParams::Target t);

    MyComboBoxText *targetCombo_;
    MyComboBoxText *viewCombo_;
    Gtk::Box *customBox_;
    MyFileChooserButton *stockFileBtn_;
    Gtk::Label *infoLabel_;
    Gtk::Label *bypassLabel_;

    Adjuster *printExposure_;
    Adjuster *lightsR_;
    Adjuster *lightsG_;
    Adjuster *lightsB_;
    Adjuster *preflash_;
    Adjuster *printGamma_;
    Adjuster *viewingFlare_;

    sigc::connection targetConn_;
    sigc::connection viewConn_;
    sigc::connection stockConn_;

    Glib::ustring stockURI_;
    Glib::ustring stockSHA256_;
    std::vector<art::engine::procparams::PrintProjectionParams::View>
        currentViewChoices_;
    std::vector<std::string> customAllowedViews_;
    art::engine::procparams::PrintProjectionParams::Target lastTarget_ =
        art::engine::procparams::PrintProjectionParams::Target::AgxNeutralV1;
    art::engine::procparams::PrintProjectionParams::View requestedCustomView_ =
        art::engine::procparams::PrintProjectionParams::View::Stock;
    bool customStockValidated_ = false;
    art::engine::PrintStockAccessPolicy accessPolicy_;
    bool interactiveStockPicked_ = false;
    art::engine::procparams::ProcParams lastEditorParams_;

    art::engine::ProcEvent EvEnabled;
    art::engine::ProcEvent EvTarget;
    art::engine::ProcEvent EvView;
    art::engine::ProcEvent EvStock;
    art::engine::ProcEvent EvPrintExposure;
    art::engine::ProcEvent EvLightsR;
    art::engine::ProcEvent EvLightsG;
    art::engine::ProcEvent EvLightsB;
    art::engine::ProcEvent EvPreflash;
    art::engine::ProcEvent EvPrintGamma;
    art::engine::ProcEvent EvViewingFlare;

    art::engine::procparams::PrintProjectionParams initial_params_;
};

}} // namespace art::gui
