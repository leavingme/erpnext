frappe.ui.form.on("Xiaohongshu Order", {
	refresh(frm) {
		if (frm.doc.sales_order) {
			frm.add_custom_button("打开销售订单", () => frappe.set_route("Form", "Sales Order", frm.doc.sales_order));
			return;
		}
		const history = frm.doc.review_status === "已履约历史单";
		if (!history && frm.doc.review_status !== "待核对建单") return;
		frm.add_custom_button(history ? "生成历史核对草稿" : "生成销售订单草稿", () => {
			frappe.confirm(history ? "该平台订单已发货。确认创建一张仅供历史核对的草稿？" : "确认按当前商品和仓库映射生成草稿？", async () => {
				const { message } = await frappe.call({
					method: "erpnext.erpnext_integrations.doctype.xiaohongshu_order.xiaohongshu_order.make_sales_order",
					args: { name: frm.doc.name, historical: history ? 1 : 0 },
					freeze: true,
				});
				frappe.set_route("Form", "Sales Order", message.sales_order);
			});
		});
	},
});
