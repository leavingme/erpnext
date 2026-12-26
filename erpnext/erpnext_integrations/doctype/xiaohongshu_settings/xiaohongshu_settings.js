frappe.ui.form.on("Xiaohongshu Settings", {
	async refresh(frm) {
		if (frm.is_dirty() || !frm.doc.app_id || !frm.doc.seller_id || !frm.doc.app_secret) return;
		const method = "erpnext.erpnext_integrations.doctype.xiaohongshu_settings.xiaohongshu_settings";
		frm.add_custom_button("发起店铺授权", async () => {
			await frappe.call(`${method}.begin_authorization`);
			frappe.msgprint("请在 15 分钟内，用同一浏览器打开小红书开放平台中的店铺授权链接。回到 ERPNext 后确认授权。");
		});

		const { message: status } = await frappe.call({ method: `${method}.authorization_status`, type: "GET" });
		frm.set_intro(status.authorized ? "小红书店铺已授权" : "等待小红书店铺授权", status.authorized ? "green" : "orange");
		if (status.authorized) {
			frm.add_custom_button("测试订单接口", async () => {
				const { message } = await frappe.call(`${method}.test_order_list`);
				frappe.msgprint(`读取成功，最近 ${message.hours} 小时有 ${message.total} 笔订单。`);
			});
		}
	},
});
