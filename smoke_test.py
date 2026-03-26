import app


def main() -> None:
    clients = app.fetch_accessible_client_accounts()
    if not clients.empty:
        selectable = clients[clients["Manager"] == False]  # noqa: E712
        if not selectable.empty:
            customer_id = str(selectable.iloc[0]["Customer ID"])
        else:
            customer_id = None
    else:
        customer_id = None

    # Smoke test: letzte 7 Tage
    import datetime as _dt

    today = _dt.date.today()
    start = today - _dt.timedelta(days=6)
    df = app.fetch_campaign_kpis(
        start_date_iso=start.isoformat(),
        end_date_iso=today.isoformat(),
        only_serving=True,
        only_enabled=True,
        customer_id_override=customer_id,
    )
    print("rows", len(df))
    if not df.empty:
        print(df.head(5).to_string(index=False))


if __name__ == "__main__":
    main()

