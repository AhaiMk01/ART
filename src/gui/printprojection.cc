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

#include "printprojection.h"
#include "../engine/eventmapper.h"
#include "../engine/ipprintprojection.h"
#include "../engine/refreshmap.h"
#include "options.h"
#include <algorithm>

namespace art { namespace gui {

using namespace utils;
using namespace art::engine;
using namespace art::engine::procparams;

PrintProjection::PrintProjection()
    : FoldableToolPanel(this, "printprojection", M("TP_PRINTPROJECTION_LABEL"),
                        false, true, true)
{
    auto m = ProcEventMapper::getInstance();
    const int EV_STAGE3 =
        art::engine::LUMINANCECURVE | art::engine::M_MONITOR;
    EvEnabled = m->newEvent(EV_STAGE3 | art::engine::M_AUTOEXP,
                            "HISTORY_MSG_PRINTPROJECTION_ENABLED");
    EvTarget = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_TARGET");
    EvView = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_VIEW");
    EvStock = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_STOCK");
    EvPrintExposure =
        m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_EXPOSURE");
    EvLightsR = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_LIGHTS_R");
    EvLightsG = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_LIGHTS_G");
    EvLightsB = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_LIGHTS_B");
    EvPreflash =
        m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_PREFLASH");
    EvPrintGamma = m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_GAMMA");
    EvViewingFlare =
        m->newEvent(EV_STAGE3, "HISTORY_MSG_PRINTPROJECTION_FLARE");
    EvToolReset.set_action(EV_STAGE3 | art::engine::M_AUTOEXP);

    // Bypass warning banner
    bypassLabel_ = Gtk::manage(new Gtk::Label());
    bypassLabel_->set_line_wrap(true);
    bypassLabel_->set_xalign(0.f);
    bypassLabel_->set_no_show_all(true);
    pack_start(*bypassLabel_, Gtk::PACK_SHRINK, 2);

    // Target selector
    Gtk::Box *targetBox = Gtk::manage(new Gtk::Box(Gtk::ORIENTATION_HORIZONTAL));
    targetBox->set_spacing(4);
    Gtk::Label *tLbl = Gtk::manage(new Gtk::Label(M("TP_PRINTPROJECTION_TARGET")));
    targetCombo_ = Gtk::manage(new MyComboBoxText());
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_AGX"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_2383"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_2393"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_ENDURA"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_FUJI_CA2"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_PORTRA_ENDURA"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_SUPRA_ENDURA"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_ULTRA_ENDURA"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_EKTACOLOR_EDGE"));
    targetCombo_->append(M("TP_PRINTPROJECTION_TARGET_CUSTOM"));
    targetCombo_->set_active(0);
    targetConn_ = targetCombo_->signal_changed().connect(
        sigc::mem_fun(*this, &PrintProjection::onTargetChanged));
    targetBox->pack_start(*tLbl, Gtk::PACK_SHRINK);
    targetBox->pack_start(*targetCombo_, Gtk::PACK_EXPAND_WIDGET);
    pack_start(*targetBox, Gtk::PACK_SHRINK, 2);

    // View selector (dynamically populated per target/stock)
    Gtk::Box *viewBox = Gtk::manage(new Gtk::Box(Gtk::ORIENTATION_HORIZONTAL));
    viewBox->set_spacing(4);
    Gtk::Label *vLbl = Gtk::manage(new Gtk::Label(M("TP_PRINTPROJECTION_VIEW")));
    viewCombo_ = Gtk::manage(new MyComboBoxText());
    viewConn_ = viewCombo_->signal_changed().connect(
        sigc::mem_fun(*this, &PrintProjection::onViewChanged));
    viewBox->pack_start(*vLbl, Gtk::PACK_SHRINK);
    viewBox->pack_start(*viewCombo_, Gtk::PACK_EXPAND_WIDGET);
    pack_start(*viewBox, Gtk::PACK_SHRINK, 2);

    // Custom stock JSON file chooser
    customBox_ = Gtk::manage(new Gtk::Box(Gtk::ORIENTATION_HORIZONTAL));
    customBox_->set_spacing(4);
    Gtk::Label *cLbl =
        Gtk::manage(new Gtk::Label(M("TP_PRINTPROJECTION_CUSTOM_STOCK")));
    stockFileBtn_ = Gtk::manage(new MyFileChooserButton(
        M("TP_PRINTPROJECTION_CUSTOM_STOCK"), Gtk::FILE_CHOOSER_ACTION_OPEN));
    auto filter = Gtk::FileFilter::create();
    filter->set_name("Print Stock JSON (*.json)");
    filter->add_pattern("*.json");
    stockFileBtn_->add_filter(filter);
    stockConn_ = stockFileBtn_->signal_file_set().connect(
        sigc::mem_fun(*this, &PrintProjection::onStockFileChanged));
    customBox_->pack_start(*cLbl, Gtk::PACK_SHRINK);
    customBox_->pack_start(*stockFileBtn_, Gtk::PACK_EXPAND_WIDGET);
    customBox_->set_no_show_all(true);
    pack_start(*customBox_, Gtk::PACK_SHRINK, 2);

    // Stock info / validation status label
    infoLabel_ = Gtk::manage(new Gtk::Label());
    infoLabel_->set_line_wrap(true);
    infoLabel_->set_xalign(0.f);
    pack_start(*infoLabel_, Gtk::PACK_SHRINK, 2);

    // Print sliders
    printExposure_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_EXPOSURE"), -8.0, 8.0, 0.05, 0.0));
    lightsR_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_LIGHTS_R"), -100.0, 100.0, 0.5, 0.0));
    lightsG_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_LIGHTS_G"), -100.0, 100.0, 0.5, 0.0));
    lightsB_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_LIGHTS_B"), -100.0, 100.0, 0.5, 0.0));
    preflash_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_PREFLASH"), 0.0, 100.0, 0.1, 0.0));
    printGamma_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_GAMMA"), 0.25, 4.0, 0.01, 1.0));
    viewingFlare_ = Gtk::manage(
        new Adjuster(M("TP_PRINTPROJECTION_FLARE"), 0.0, 20.0, 0.1, 0.0));

    Adjuster *adjs[] = {printExposure_, lightsR_, lightsG_, lightsB_,
                        preflash_, printGamma_, viewingFlare_};
    for (auto *a : adjs) {
        a->delay = options.adjusterMaxDelay;
        a->setAdjusterListener(this);
        pack_start(*a);
    }

    set_tooltip_text(M("TP_PRINTPROJECTION_TOOLTIP"));
    show_all_children();
    updateSensitivityAndInfo(false, PrintProjectionParams::View::Stock);
}

PrintProjectionParams::Target PrintProjection::currentTarget() const
{
    switch (targetCombo_->get_active_row_number()) {
    case 1:
        return PrintProjectionParams::Target::Kodak2383V1;
    case 2:
        return PrintProjectionParams::Target::Kodak2393V1;
    case 3:
        return PrintProjectionParams::Target::KodakEnduraPremierV1;
    case 4:
        return PrintProjectionParams::Target::FujiCrystalArchiveTypeIIV1;
    case 5:
        return PrintProjectionParams::Target::KodakPortraEnduraV1;
    case 6:
        return PrintProjectionParams::Target::KodakSupraEnduraV1;
    case 7:
        return PrintProjectionParams::Target::KodakUltraEnduraV1;
    case 8:
        return PrintProjectionParams::Target::KodakEktacolorEdgeV1;
    case 9:
        return PrintProjectionParams::Target::Custom;
    case 0:
    default:
        return PrintProjectionParams::Target::AgxNeutralV1;
    }
}

PrintProjectionParams::View PrintProjection::currentView() const
{
    const int idx = viewCombo_->get_active_row_number();
    if (idx >= 0 && static_cast<size_t>(idx) < currentViewChoices_.size()) {
        return currentViewChoices_[static_cast<size_t>(idx)];
    }
    return PrintProjectionParams::View::Stock;
}

void PrintProjection::setTargetCombo(PrintProjectionParams::Target t)
{
    int idx = 0;
    switch (t) {
    case PrintProjectionParams::Target::AgxNeutralV1:
        idx = 0;
        break;
    case PrintProjectionParams::Target::Kodak2383V1:
        idx = 1;
        break;
    case PrintProjectionParams::Target::Kodak2393V1:
        idx = 2;
        break;
    case PrintProjectionParams::Target::KodakEnduraPremierV1:
        idx = 3;
        break;
    case PrintProjectionParams::Target::FujiCrystalArchiveTypeIIV1:
        idx = 4;
        break;
    case PrintProjectionParams::Target::KodakPortraEnduraV1:
        idx = 5;
        break;
    case PrintProjectionParams::Target::KodakSupraEnduraV1:
        idx = 6;
        break;
    case PrintProjectionParams::Target::KodakUltraEnduraV1:
        idx = 7;
        break;
    case PrintProjectionParams::Target::KodakEktacolorEdgeV1:
        idx = 8;
        break;
    case PrintProjectionParams::Target::Custom:
        idx = 9;
        break;
    }
    targetCombo_->set_active(idx);
}

void PrintProjection::rebuildViewCombo(PrintProjectionParams::View desiredView)
{
    const auto t = currentTarget();
    std::vector<PrintProjectionParams::View> choices;
    const auto pushUnique = [&choices](PrintProjectionParams::View v) {
        if (std::find(choices.begin(), choices.end(), v) == choices.end()) {
            choices.push_back(v);
        }
    };
    pushUnique(PrintProjectionParams::View::Stock);

    if (t == PrintProjectionParams::Target::Custom) {
        for (const auto &vs : customAllowedViews_) {
            if (vs == "fixed") {
                pushUnique(PrintProjectionParams::View::Fixed);
            } else if (vs == "xenon") {
                pushUnique(PrintProjectionParams::View::Xenon);
            } else if (vs == "d50") {
                pushUnique(PrintProjectionParams::View::D50);
            } else if (vs == "d65") {
                pushUnique(PrintProjectionParams::View::D65);
            } else if (vs == "embedded") {
                pushUnique(PrintProjectionParams::View::Embedded);
            }
        }
    } else {
        for (const auto v : getAllowedViewsForTarget(t)) {
            pushUnique(v);
        }
    }

    auto viewLabel = [](PrintProjectionParams::View v) -> Glib::ustring {
        switch (v) {
        case PrintProjectionParams::View::Fixed:
            return M("TP_PRINTPROJECTION_VIEW_FIXED");
        case PrintProjectionParams::View::Xenon:
            return M("TP_PRINTPROJECTION_VIEW_XENON");
        case PrintProjectionParams::View::D50:
            return M("TP_PRINTPROJECTION_VIEW_D50");
        case PrintProjectionParams::View::D65:
            return M("TP_PRINTPROJECTION_VIEW_D65");
        case PrintProjectionParams::View::Embedded:
            return M("TP_PRINTPROJECTION_VIEW_EMBEDDED");
        case PrintProjectionParams::View::Stock:
        default:
            return M("TP_PRINTPROJECTION_VIEW_STOCK");
        }
    };

    ConnectionBlocker vb(viewConn_);
    currentViewChoices_ = choices;
    viewCombo_->remove_all();
    int activeIdx = 0;
    for (size_t i = 0; i < currentViewChoices_.size(); ++i) {
        viewCombo_->append(viewLabel(currentViewChoices_[i]));
        if (currentViewChoices_[i] == desiredView) {
            activeIdx = static_cast<int>(i);
        }
    }
    viewCombo_->set_active(activeIdx);
    viewCombo_->set_sensitive(currentViewChoices_.size() > 1);
}

void PrintProjection::updateSensitivityAndInfo(
    bool allowCustomFileAccess, PrintProjectionParams::View desiredView)
{
    const auto t = currentTarget();
    const bool isAgx = (t == PrintProjectionParams::Target::AgxNeutralV1);
    const bool isCustom = (t == PrintProjectionParams::Target::Custom);
    customStockValidated_ = false;

    printExposure_->set_sensitive(!isAgx);
    lightsR_->set_sensitive(!isAgx);
    lightsG_->set_sensitive(!isAgx);
    lightsB_->set_sensitive(!isAgx);
    preflash_->set_sensitive(!isAgx);
    printGamma_->set_sensitive(!isAgx);
    viewingFlare_->set_sensitive(!isAgx);

    if (isCustom) {
        customBox_->show_all();
    } else {
        customBox_->hide();
    }

    if (isAgx) {
        customAllowedViews_.clear();
        infoLabel_->set_text(M("TP_PRINTPROJECTION_INFO_AGX"));
    } else if (isCustom) {
        if (stockURI_.empty()) {
            customAllowedViews_.clear();
            infoLabel_->set_text(M("TP_PRINTPROJECTION_INFO_NO_CUSTOM"));
        } else if (!allowCustomFileAccess) {
            // P1 #5: Defer filesystem stat/open/validation when disabled.
            customAllowedViews_.clear();
            infoLabel_->set_text(Glib::ustring::compose(
                M("TP_PRINTPROJECTION_INFO_CUSTOM_DORMANT"),
                Glib::path_get_basename(stockURI_)));
        } else {
            PrintStock st;
            PrintProjectionError err;
            const PrintStockAccessPolicy *policyPtr =
                accessPolicy_.enforced ? &accessPolicy_ : nullptr;
            if (validatePrintStockFile(stockURI_, st, err, policyPtr)) {
                {
                    ConnectionBlocker sb(stockConn_);
                    if (!st.sourcePath.empty()) {
                        stockFileBtn_->set_filename(st.sourcePath);
                    }
                }
                customAllowedViews_ = st.allowedViews;
                customStockValidated_ = true;
                const std::string shortActual = st.sha256.substr(0, 12);
                Glib::ustring digestNote;
                if (stockSHA256_.empty()) {
                    digestNote = Glib::ustring("sha256 ") + shortActual +
                                 " (unpinned)";
                } else if (stockSHA256_.raw() == st.sha256) {
                    digestNote = M("TP_PRINTPROJECTION_DIGEST_MATCH") + " (" +
                                 shortActual + ")";
                } else {
                    digestNote = Glib::ustring::compose(
                        M("TP_PRINTPROJECTION_DIGEST_MISMATCH"),
                        stockSHA256_.substr(0, 12), Glib::ustring(shortActual));
                }
                infoLabel_->set_text(Glib::ustring::compose(
                    "%1 (%2, %3) - %4", st.name, st.modelTypeString(),
                    st.provenance.method, digestNote));
            } else {
                {
                    ConnectionBlocker sb(stockConn_);
                    stockFileBtn_->unselect_all();
                }
                customAllowedViews_.clear();
                customStockValidated_ = false;
                infoLabel_->set_text(Glib::ustring("Error: ") + err.full());
            }
        }
    } else {
        customAllowedViews_.clear();
        PrintStock st;
        PrintProjectionError err;
        if (loadBuiltInPrintStock(t, st, err)) {
            infoLabel_->set_text(Glib::ustring::compose(
                "%1 (%2, %3, sha256 %4) - %5\n%6", st.name,
                st.modelTypeString(), st.provenance.method,
                st.sha256.substr(0, 12), st.provenance.license,
                M("TP_PRINTPROJECTION_INFO_CREDITS")));
        } else {
            infoLabel_->set_text(Glib::ustring("Unavailable: ") + err.full());
        }
    }

    rebuildViewCombo(desiredView);
}

void PrintProjection::updateBypassBanner(const ProcParams *pp)
{
    if (!pp) {
        bypassLabel_->hide();
        return;
    }
    lastEditorParams_ = *pp;
    if (!pp->printProjection.enabled) {
        bypassLabel_->hide();
        return;
    }
    ProcParams eff;
    std::vector<std::string> suppressed;
    resolveEffectiveProcParams(*pp, eff, &suppressed);
    if (suppressed.empty()) {
        bypassLabel_->hide();
        return;
    }
    std::string list;
    for (size_t i = 0; i < suppressed.size(); ++i) {
        if (i) {
            list += ", ";
        }
        list += suppressed[i];
    }
    bypassLabel_->set_markup(
        "<i>" +
        Glib::Markup::escape_text(Glib::ustring::compose(
            M("TP_PRINTPROJECTION_BYPASS_NOTICE"), Glib::ustring(list))) +
        "</i>");
    bypassLabel_->show();
}

void PrintProjection::setAccessPolicy(const PrintStockAccessPolicy &policy)
{
    accessPolicy_ = policy;
    interactiveStockPicked_ = false;
}

void PrintProjection::clearAccessPolicy()
{
    accessPolicy_ = PrintStockAccessPolicy();
}

bool PrintProjection::consumeInteractiveStockPick()
{
    const bool v = interactiveStockPicked_;
    interactiveStockPicked_ = false;
    return v;
}

void PrintProjection::read(const ProcParams *pp)
{
    disableListener();
    ConnectionBlocker tb(targetConn_);
    ConnectionBlocker vb(viewConn_);
    ConnectionBlocker sb(stockConn_);

    lastEditorParams_ = *pp;
    setEnabled(pp->printProjection.enabled);
    setTargetCombo(pp->printProjection.target);
    lastTarget_ = pp->printProjection.target;
    stockURI_ = pp->printProjection.stockURI;
    stockSHA256_ = pp->printProjection.stockSHA256;
    // P2 I: Preserve the requested Custom View across dormant (disabled) or
    // temporarily unavailable stock files instead of overwriting it with Stock.
    requestedCustomView_ =
        (pp->printProjection.target == PrintProjectionParams::Target::Custom)
            ? pp->printProjection.view
            : PrintProjectionParams::View::Stock;
    customStockValidated_ = false;

    const bool activeCustom =
        pp->printProjection.enabled &&
        pp->printProjection.target == PrintProjectionParams::Target::Custom;
    if (!activeCustom || stockURI_.empty()) {
        stockFileBtn_->unselect_all();
    }

    printExposure_->setValue(pp->printProjection.printExposureEV);
    lightsR_->setValue(pp->printProjection.lightsRGB[0]);
    lightsG_->setValue(pp->printProjection.lightsRGB[1]);
    lightsB_->setValue(pp->printProjection.lightsRGB[2]);
    preflash_->setValue(pp->printProjection.preflash * 100.0);
    printGamma_->setValue(pp->printProjection.printGamma);
    viewingFlare_->setValue(pp->printProjection.viewingFlare * 100.0);

    updateSensitivityAndInfo(activeCustom, pp->printProjection.view);
    updateBypassBanner(pp);
    enableListener();
}

void PrintProjection::write(ProcParams *pp)
{
    pp->printProjection.enabled = getEnabled();
    pp->printProjection.version = 1;
    pp->printProjection.target = currentTarget();
    if (pp->printProjection.target == PrintProjectionParams::Target::Custom &&
        !customStockValidated_) {
        pp->printProjection.view = requestedCustomView_;
    } else {
        pp->printProjection.view = currentView();
    }
    pp->printProjection.stockURI = stockURI_;
    pp->printProjection.stockSHA256 = stockSHA256_;
    pp->printProjection.printExposureEV = printExposure_->getValue();
    pp->printProjection.lightsRGB[0] = lightsR_->getValue();
    pp->printProjection.lightsRGB[1] = lightsG_->getValue();
    pp->printProjection.lightsRGB[2] = lightsB_->getValue();
    pp->printProjection.preflash = preflash_->getValue() / 100.0;
    pp->printProjection.printGamma = printGamma_->getValue();
    pp->printProjection.viewingFlare = viewingFlare_->getValue() / 100.0;
}

void PrintProjection::setDefaults(const ProcParams *defParams)
{
    printExposure_->setDefault(defParams->printProjection.printExposureEV);
    lightsR_->setDefault(defParams->printProjection.lightsRGB[0]);
    lightsG_->setDefault(defParams->printProjection.lightsRGB[1]);
    lightsB_->setDefault(defParams->printProjection.lightsRGB[2]);
    preflash_->setDefault(defParams->printProjection.preflash * 100.0);
    printGamma_->setDefault(defParams->printProjection.printGamma);
    viewingFlare_->setDefault(defParams->printProjection.viewingFlare * 100.0);
    initial_params_ = defParams->printProjection;
}

void PrintProjection::trimValues(ProcParams *pp)
{
    printExposure_->trimValue(pp->printProjection.printExposureEV);
    lightsR_->trimValue(pp->printProjection.lightsRGB[0]);
    lightsG_->trimValue(pp->printProjection.lightsRGB[1]);
    lightsB_->trimValue(pp->printProjection.lightsRGB[2]);
    double pf = pp->printProjection.preflash * 100.0;
    preflash_->trimValue(pf);
    pp->printProjection.preflash = pf / 100.0;
    printGamma_->trimValue(pp->printProjection.printGamma);
    double vf = pp->printProjection.viewingFlare * 100.0;
    viewingFlare_->trimValue(vf);
    pp->printProjection.viewingFlare = vf / 100.0;
}

void PrintProjection::onTargetChanged()
{
    // P2 #16 & P2 I: Preserve View when compatible with the newly selected
    // target; reconcile against validated Custom allowedViews and never carry
    // an incompatible view from another target into an unvalidated Custom slot.
    const auto prevView =
        (lastTarget_ == PrintProjectionParams::Target::Custom &&
         !customStockValidated_)
            ? requestedCustomView_
            : currentView();
    const auto newTarget = currentTarget();
    lastTarget_ = newTarget;
    const bool activeCustom =
        getEnabled() && newTarget == PrintProjectionParams::Target::Custom;
    updateSensitivityAndInfo(activeCustom, prevView);
    if (newTarget == PrintProjectionParams::Target::Custom) {
        requestedCustomView_ = customStockValidated_
                                   ? currentView()
                                   : PrintProjectionParams::View::Stock;
    } else {
        requestedCustomView_ = PrintProjectionParams::View::Stock;
    }
    if (listener && getEnabled()) {
        listener->panelChanged(EvTarget, targetCombo_->get_active_text());
    }
}

void PrintProjection::onViewChanged()
{
    if (currentTarget() == PrintProjectionParams::Target::Custom) {
        requestedCustomView_ = currentView();
    }
    if (listener && getEnabled()) {
        listener->panelChanged(EvView, viewCombo_->get_active_text());
    }
}

void PrintProjection::onStockFileChanged()
{
    // Interactive GUI file chooser selection is trusted user input (non-agent).
    clearAccessPolicy();
    interactiveStockPicked_ = true;

    const auto prevView =
        customStockValidated_ ? currentView() : requestedCustomView_;
    const Glib::ustring fname = stockFileBtn_->get_filename();
    stockURI_ = fname;
    stockSHA256_.clear();
    PrintStock st;
    PrintProjectionError err;
    if (!fname.empty() && validatePrintStockFile(fname, st, err)) {
        stockSHA256_ = st.sha256;
    }
    updateSensitivityAndInfo(true, prevView);
    requestedCustomView_ = customStockValidated_
                               ? currentView()
                               : PrintProjectionParams::View::Stock;
    if (listener && getEnabled()) {
        listener->panelChanged(EvStock, Glib::path_get_basename(fname));
    }
}

void PrintProjection::adjusterChanged(Adjuster *a, double /*newval*/)
{
    if (listener && getEnabled()) {
        if (a == printExposure_) {
            listener->panelChanged(EvPrintExposure, a->getTextValue());
        } else if (a == lightsR_) {
            listener->panelChanged(EvLightsR, a->getTextValue());
        } else if (a == lightsG_) {
            listener->panelChanged(EvLightsG, a->getTextValue());
        } else if (a == lightsB_) {
            listener->panelChanged(EvLightsB, a->getTextValue());
        } else if (a == preflash_) {
            listener->panelChanged(EvPreflash, a->getTextValue());
        } else if (a == printGamma_) {
            listener->panelChanged(EvPrintGamma, a->getTextValue());
        } else if (a == viewingFlare_) {
            listener->panelChanged(EvViewingFlare, a->getTextValue());
        }
    }
}

void PrintProjection::adjusterAutoToggled(Adjuster *, bool) {}

void PrintProjection::enabledChanged()
{
    const bool isCustom =
        currentTarget() == PrintProjectionParams::Target::Custom;
    if (isCustom && customStockValidated_) {
        requestedCustomView_ = currentView();
    }
    const auto desiredView = isCustom ? requestedCustomView_ : currentView();
    const bool activeCustom = getEnabled() && isCustom;
    updateSensitivityAndInfo(activeCustom, desiredView);
    if (activeCustom && customStockValidated_) {
        requestedCustomView_ = currentView();
    }

    ProcParams live = lastEditorParams_;
    write(&live);
    updateBypassBanner(&live);

    if (listener) {
        if (get_inconsistent()) {
            listener->panelChanged(EvEnabled, M("GENERAL_UNCHANGED"));
        } else if (getEnabled()) {
            listener->panelChanged(EvEnabled, M("GENERAL_ENABLED"));
        } else {
            listener->panelChanged(EvEnabled, M("GENERAL_DISABLED"));
        }
    }
}

void PrintProjection::toolReset(bool to_initial)
{
    ProcParams pp = lastEditorParams_;
    if (to_initial) {
        pp.printProjection = initial_params_;
    } else {
        pp.printProjection = PrintProjectionParams();
    }
    pp.printProjection.enabled = getEnabled();
    read(&pp);
}

}} // namespace art::gui
