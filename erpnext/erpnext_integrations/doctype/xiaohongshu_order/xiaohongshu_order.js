frappe.ui.form.on("Xiaohongshu Order", {
	refresh(frm) {
		if (frappe.boot.hengtai_xiaohongshu_core_operations) {
			frm.set_intro("此处保留切换前的记录。最新订单及回传状态请在电商订单中查看。", "orange");
			frm.add_custom_button("打开电商订单", () => frappe.set_route("Form", "Ecommerce Order", frm.doc.name));
			return;
		}
		if (frm.doc.sales_order) {
			frm.add_custom_button("打开销售订单", () => frappe.set_route("Form", "Sales Order", frm.doc.sales_order));
			const fulfillment = "erpnext.erpnext_integrations.doctype.xiaohongshu_order.fulfillment";
			if (frm.doc.delivery_note) {
				frm.add_custom_button("打开销售出库单", () => frappe.set_route("Form", "Delivery Note", frm.doc.delivery_note));
			}
			if (frm.doc.shipping_status === "待平台核对") {
				frm.add_custom_button("查询回传结果", async () => {
					const { message } = await frappe.call({
						method: `${fulfillment}.reconcile_waybill`, args: { name: frm.doc.name }, freeze: true,
					});
					frappe.msgprint(message.message || message.status);
					frm.reload_doc();
				});
			} else if (!frm.doc.shipping_status && frm.doc.platform_status === 4
				&& ["red_bonded", "red_auto"].includes(JSON.parse(frm.doc.items_json || "{}").logistics)) {
				frm.add_custom_button("回传运单", async () => {
					const { message } = await frappe.call({
						method: `${fulfillment}.shipping_options`, type: "GET", args: { name: frm.doc.name },
					});
					if (!message.notes.length) {
						frappe.msgprint("请从关联销售订单提交整单销售出库单，并在运输信息填写实际运单号。");
						return;
					}
					const carriers = Object.entries(message.carriers).map(([code, label]) => `${code} | ${label}`);
					frappe.prompt([
						{ fieldname: "delivery_note", label: "销售出库单", fieldtype: "Select", options: ["", ...message.notes.map(note => note.name)], reqd: 1 },
						{ fieldname: "carrier", label: "实际快递公司", fieldtype: "Select", options: ["", ...carriers], reqd: 1 },
					], async (values) => {
						const { message: verified } = await frappe.call({
							method: `${fulfillment}.verify_delivery_note`, type: "GET",
							args: { name: frm.doc.name, delivery_note: values.delivery_note }, freeze: true,
						});
						const escape = frappe.utils.escape_html;
						const carrier = escape(values.carrier);
						const waybill = escape(verified.waybill);
						const warehouse = escape(verified.warehouse);
						const packed = verified.packed_items.map(row =>
							`${escape(row.item_code)} × ${escape(String(row.qty))} ${escape(row.uom)}`
						).join("、");
						const details = [`出库仓 ${warehouse}`];
						if (verified.transporter_name) details.push(`出库单承运商 ${escape(verified.transporter_name)}`);
						if (packed) details.push(`套装出库明细 ${packed}`);
						frappe.confirm(`${details.join("<br>")}<br>确认包裹已交运，并将 ${carrier} 的运单 ${waybill} 回传小红书？`, async () => {
							const { message: result } = await frappe.call({
								method: `${fulfillment}.send_waybill`, freeze: true,
								args: { name: frm.doc.name, delivery_note: values.delivery_note, carrier_code: values.carrier.split(" | ")[0] },
							});
							frappe.msgprint(result.message || result.status);
							frm.reload_doc();
						});
					}, "选择要回传的出库单和快递公司", "核对运单");
				});
			}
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
