import json
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


class RaiffeisenController(http.Controller):
    _return_url = "/payment/raiffeisen/return"
    _webhook_url = "/payment/raiffeisen/webhook"

    @http.route(
        _return_url,
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        save_session=False,
    )
    def raiffeisen_return(self, **data):
        """Handle customer return from RaiAccept payment page.

        After payment, the gateway redirects the customer back here
        via successUrl / failUrl / cancelUrl.
        """
        _logger.info(
            "Raiffeisen return with ref=%s", data.get("ref", "N/A")
        )

        # Odoo 20: queue the data; the processing cron (woken by the
        # /payment/status page) asks the gateway in _apply_updates.
        # Only the reference is taken from the browser: the status is
        # always read from the gateway, and nothing else in the URL (our
        # own payload flags, uploaded files) may reach the payload.
        ref = data.get("ref")
        if isinstance(ref, str) and ref:
            tx_sudo = request.env["payment.transaction"].sudo()._search_by_reference(
                "raiffeisen", {"ref": ref}
            )
            if tx_sudo:
                tx_sudo._record({"ref": ref})

        return request.redirect("/payment/status")

    @http.route(
        _webhook_url,
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def raiffeisen_webhook(self, **data):
        """Handle asynchronous webhook notifications from RaiAccept.

        Defense-in-depth (added 19.0.1.6.0 — Codex review on PR #76,
        revised after Codex P1 on PR #78):

          1. Source IP allowlist — reject HTTP 403 when remote_addr
             is not in the merchant's `raiffeisen_webhook_allowed_ips`
             config. Bypassed when the field is empty (log-only mode
             so a misconfigured allowlist can't accidentally lock the
             merchant out of receiving webhooks during onboarding).

             remote_addr is taken straight from
             `request.httprequest.remote_addr`. We do NOT trust the
             X-Forwarded-For header in this controller because that
             header is client-controlled and a forged
             "X-Forwarded-For: 195.85.198.15" would otherwise bypass
             the allowlist. Operators behind a reverse proxy MUST
             enable Odoo's proxy_mode (odoo.conf `proxy_mode = True`),
             which makes werkzeug rewrite remote_addr from the
             trusted-hop XFF chain. Without proxy_mode, remote_addr
             is the proxy IP — admin should allowlist that proxy IP.

          2. Signature verification — invoked when
             `raiffeisen_webhook_signature_mode` is `warn` or
             `enforce`. The verifier itself is a stub today (the JSON
             canonicalization scheme needs to be confirmed against
             real prod payloads); see
             `_raiffeisen_verify_webhook_signature` docstring for the
             roadmap. In `enforce` mode the controller rejects unless
             the verifier returns True (so a stub returning None is
             treated as "verification failed" — by design, an admin
             enabling enforce while the verifier is unimplemented
             gets a hard-fail rather than silent acceptance). In
             `warn` mode mismatches and unverified payloads are
             logged but the request still processes.

          3. Authoritative re-fetch — `_apply_updates` queries the
             gateway directly for amount + currency, so even an
             unsigned (or replayed) webhook cannot mark an order paid
             unless the gateway itself confirms the transaction. This
             is the primary protection today and stays in place
             regardless of the IP / signature checks above.

        The two new checks are deliberately additive and conservative
        by default — out of the box the controller behaves exactly as
        in 19.0.1.5.0 (no rejections, just structured audit logs)
        until the merchant configures the allowlist / cert.
        """
        # ----- Source IP audit -----
        # NOTE: deliberately NOT reading X-Forwarded-For here — that
        # header is client-controlled and trusting its first hop would
        # let an attacker bypass the IP allowlist by forging it. Odoo
        # already rewrites remote_addr from XFF when proxy_mode is on
        # (recommended for any reverse-proxy deployment); when it's
        # off, remote_addr is the direct connection IP.
        remote_ip = request.httprequest.remote_addr or "?"

        # ----- IP allowlist, before anything is looked up -----
        # A source no Raiffeisen provider accepts is turned away without
        # touching the transactions, so it cannot probe which order or
        # transaction ids exist. The provider of the payment is checked
        # again once the payment is known.
        providers = request.env["payment.provider"].sudo().search(
            [("code", "=", "raiffeisen")]
        )
        if not providers:
            _logger.warning(
                "Raiffeisen webhook: no raiffeisen provider configured "
                "(remote_ip=%s)", remote_ip,
            )
            return request.make_json_response(
                {"error": "provider not configured"}, status=503,
            )
        if not any(p._raiffeisen_webhook_ip_allowed(remote_ip)[0] for p in providers):
            _logger.warning(
                "Raiffeisen webhook REJECTED: ip %s not in any allowlist",
                remote_ip,
            )
            return request.make_json_response(
                {"error": "source ip not allowed"}, status=403,
            )

        # ----- Parse JSON body -----
        try:
            payload = json.loads(request.httprequest.data or b"{}")
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
            _logger.warning(
                "Raiffeisen webhook: invalid JSON payload (remote_ip=%s)",
                remote_ip,
            )
            return request.make_json_response(
                {"error": "invalid payload"}, status=400
            )

        if not isinstance(payload, dict):
            _logger.warning(
                "Raiffeisen webhook: payload is not a JSON object "
                "(remote_ip=%s)", remote_ip,
            )
            return request.make_json_response(
                {"error": "expected JSON object"}, status=400
            )

        # Validate nested structures are dicts
        order_data = payload.get("order", {})
        tx_data = payload.get("transaction", {})
        if not isinstance(order_data, dict) or not isinstance(tx_data, dict):
            _logger.warning(
                "Raiffeisen webhook: order/transaction not dicts "
                "(remote_ip=%s)", remote_ip,
            )
            return request.make_json_response(
                {"error": "malformed payload structure"}, status=400
            )

        notification_data = {
            "orderIdentification": order_data.get(
                "orderIdentification"
            ),
            "merchantOrderReference": order_data.get(
                "merchantOrderReference"
            ),
            "status": order_data.get("status", ""),
            "transactionId": tx_data.get("transactionId"),
            "transactionType": tx_data.get("transactionType"),
        }

        # ----- Transaction and provider lookup -----
        # The security config (IP allowlist, signature mode) is that of
        # the provider that handled the payment, never "some" Raiffeisen
        # provider. An unknown payment is acknowledged and ignored.
        for key in ("orderIdentification", "merchantOrderReference", "transactionId"):
            if notification_data[key] is not None and not isinstance(
                notification_data[key], (str, int)
            ):
                _logger.warning(
                    "Raiffeisen webhook: %s is not a scalar (remote_ip=%s)",
                    key, remote_ip,
                )
                return request.make_json_response(
                    {"error": "malformed payload structure"}, status=400
                )
        tx_sudo = request.env["payment.transaction"].sudo()._search_by_reference(
            "raiffeisen", notification_data
        )
        if not tx_sudo:
            _logger.warning(
                "Raiffeisen webhook: no transaction for order=%s "
                "(remote_ip=%s)",
                order_data.get("orderIdentification", "?"), remote_ip,
            )
            return ""
        provider = tx_sudo.provider_id

        # ----- IP allowlist enforcement -----
        ip_ok, ip_reason = provider._raiffeisen_webhook_ip_allowed(remote_ip)
        if not ip_ok:
            _logger.warning(
                "Raiffeisen webhook REJECTED: %s (remote_ip=%s)",
                ip_reason, remote_ip,
            )
            return request.make_json_response(
                {"error": "source ip not allowed"}, status=403,
            )

        # ----- Signature verification (mode-driven) -----
        # Codex (PR #78) flagged that returning None from the stub
        # verifier silently accepted requests in `enforce` mode even
        # though the field help advertises enforce as rejecting
        # invalid/missing signatures. Fixed: enforce now requires
        # sig_ok is True; everything else (False AND None) is
        # rejected. Admin enabling enforce while the verifier is
        # still a stub will hard-fail webhooks — exactly what they
        # asked for, and a strong signal to wait until the real
        # verifier ships before flipping the switch.
        sig = (
            payload.get("signature")
            or payload.get("Signature")
            or tx_data.get("signature")
            or ""
        )
        sig_ok, sig_reason = provider._raiffeisen_verify_webhook_signature(
            payload, sig,
        )
        mode = provider.raiffeisen_webhook_signature_mode
        if mode == "enforce" and sig_ok is not True:
            _logger.warning(
                "Raiffeisen webhook REJECTED: signature %s "
                "(remote_ip=%s, order=%s, mode=enforce)",
                sig_reason, remote_ip,
                order_data.get("orderIdentification", "?"),
            )
            return request.make_json_response(
                {"error": "invalid or unverified signature"}, status=403,
            )
        if mode == "warn" and sig_ok is False:
            _logger.warning(
                "Raiffeisen webhook signature mismatch (warn-only): %s "
                "(remote_ip=%s, order=%s)",
                sig_reason, remote_ip,
                order_data.get("orderIdentification", "?"),
            )
        # sig_ok is None when the verifier is the stub or the mode is
        # "off"; in `off`/`warn` we still log it so prod operators can
        # audit the gap.

        # Log only non-PII identifiers — no customer data
        _logger.info(
            "Raiffeisen webhook ACCEPTED: order=%s status=%s txType=%s "
            "remote_ip=%s ip_check=%s sig_check=%s",
            order_data.get("orderIdentification", "?"),
            order_data.get("status", "?"),
            tx_data.get("transactionType", "?"),
            remote_ip,
            ip_reason,
            sig_reason,
        )

        # Odoo 20: queue the data; the processing cron locks the
        # transaction and asks the gateway in _apply_updates, so the
        # webhook, the return and the status poll can no longer race.
        tx_sudo._record(notification_data)

        # Acknowledge receipt — RaiAccept expects HTTP 200
        return ""
