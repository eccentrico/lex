"""dcf_valuation: a scenario grid, never a point estimate (see services/valuation/dcf.py)."""
from lex.tools.common import _err, _ok


def handle_dcf_valuation(args: dict, **kwargs) -> str:
    from services.valuation import dcf
    try:
        from services.indian_data import fundamental_service
        symbol = str(args["symbol"]).strip().upper()
        enriched = fundamental_service.get_enriched_fundamentals(symbol)
        return _ok(dcf.build_dcf(
            symbol, enriched,
            growths=args.get("growth_pct"), waccs=args.get("wacc_pct"),
            terminal_growth=args.get("terminal_growth_pct"),
            base_fcf_cr=args.get("base_fcf_cr"),
            net_debt_override_cr=args.get("net_debt_cr")))
    except dcf.DCFUnavailable as e:
        return _err(f"DCF unavailable: {e}")
    except Exception as e:
        return _err(e)
