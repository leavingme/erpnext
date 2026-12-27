frappe.ui.form.on("Xiaohongshu Shop", {
	async refresh(frm) {
		if (frappe.boot.hengtai_xiaohongshu_core_stores) {
			frm.disable_save();
			frm.set_intro("已迁移至电商核心，请通过电商店铺维护配置和授权。", "blue");
			frm.add_custom_button("电商店铺", () => frappe.set_route("List", "Ecommerce Store"));
			return;
		}
		if (frm.is_new() || frm.is_dirty()) return;

		if (frappe.boot.hengtai_xiaohongshu_core_mapping) {
			frm.set_df_property("sku_mapping", "read_only", 1);
			frm.set_df_property("sku_mapping", "description", "商品映射已迁移，请在「电商商品映射」维护。");
			frm.add_custom_button("电商商品映射", () => {
				frappe.route_options = { integration: "Hengtai Ecommerce", custom_xhs_seller_id: frm.doc.seller_id };
				frappe.set_route("List", "Ecommerce Item");
			});
		}

		const settings = "erpnext.erpnext_integrations.doctype.xiaohongshu_settings.xiaohongshu_settings";
		const args = { seller_id: frm.doc.seller_id };
		frm.add_custom_button("发起店铺授权", async () => {
			await frappe.call({ method: `${settings}.begin_authorization`, args });
			frappe.msgprint("请在 15 分钟内用同一浏览器打开小红书开放平台为本店生成的授权链接，确认店铺后授权。");
		});
		frm.add_custom_button("查看店铺订单", () => {
			frappe.route_options = { seller_id: frm.doc.seller_id };
			frappe.set_route("List", "Xiaohongshu Order");
		});

		const { message: status } = await frappe.call({ method: `${settings}.authorization_status`, type: "GET", args });
		frm.set_intro(status.authorized ? "小红书店铺已授权" : "等待小红书店铺授权", status.authorized ? "green" : "orange");
		if (!status.authorized) return;
		frm.add_custom_button("测试订单接口", async () => {
			const { message } = await frappe.call({ method: `${settings}.test_order_list`, args });
			frappe.msgprint(`读取成功，最近 ${message.hours} 小时有 ${message.total} 笔订单。`);
		});
		frm.add_custom_button("同步小红书订单", () => {
			frappe.prompt([
				{ fieldname: "start_time", label: "开始时间", fieldtype: "Datetime", reqd: 1 },
				{ fieldname: "end_time", label: "结束时间", fieldtype: "Datetime", default: frappe.datetime.now_datetime(), reqd: 1 },
			], async (values) => {
				const { message } = await frappe.call({
					method: "erpnext.erpnext_integrations.doctype.xiaohongshu_order.xiaohongshu_order.sync_orders",
					args: { ...args, ...values }, freeze: true,
				});
				frappe.msgprint(`读取 ${message.received} 笔，新增 ${message.created} 笔，已存在 ${message.existing} 笔。`);
			}, "同步订单（时间跨度最多 24 小时）", "同步");
		});
	},
});
