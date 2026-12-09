import { Component, onWillStart, useState } from "@odoo/owl";
import { Dropdown } from "@web/core/dropdown/dropdown";
import { useDropdownState } from "@web/core/dropdown/dropdown_hooks";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { user } from "@web/core/user";
import { useService } from "@web/core/utils/hooks";

/** Show active store statuses and open the corresponding Odoo views. */
export class StoreStatusMenu extends Component {
    static template = "omni_core.StoreStatusMenu";
    static components = { Dropdown, DropdownItem };
    static props = {};

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.dropdown = useDropdownState();
        this.state = useState({ visible: false, loaded: false, loading: false, stores: [] });
        onWillStart(async () => {
            this.state.visible = await user.hasGroup("omni_core.group_omni_user");
            if (this.state.visible) {
                await this.loadStatus();
            }
        });
    }

    /** Refresh the badge and menu from the same status snapshot. */
    async loadStatus() {
        this.state.loading = true;
        try {
            this.state.stores = await this.orm.call("omni.store", "omni_systray_status", []);
            this.state.loaded = true;
        } finally {
            this.state.loading = false;
        }
    }

    onBeforeOpen() {
        return this.loadStatus();
    }

    get worstLevel() {
        if (this.state.stores.some((store) => store.level === "danger")) {
            return "danger";
        }
        return this.state.stores.some((store) => store.level === "warning") ? "warning" : "ok";
    }

    levelDotClass(level) {
        if (level === "danger") {
            return "bg-danger";
        }
        return level === "warning" ? "bg-warning" : "bg-success";
    }

    get neverSynced() {
        return _t("Never synced");
    }

    openStore(storeId) {
        this.dropdown.close();
        return this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "omni.store",
            res_id: storeId,
            views: [[false, "form"]],
        });
    }

    openOverview() {
        this.dropdown.close();
        return this.action.doAction("omni_core.action_omni_overview");
    }
}

registry.category("systray").add("omni_core.StoreStatusMenu", { Component: StoreStatusMenu }, { sequence: 40 });
