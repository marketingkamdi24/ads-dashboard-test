import os
from datetime import date, timedelta, datetime, timezone

import pandas as pd
import streamlit as st
from dotenv import load_dotenv
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from streamlit_autorefresh import st_autorefresh
from google.protobuf.field_mask_pb2 import FieldMask


load_dotenv()


def _get_env_bool(key: str, default: bool = False) -> bool:
    v = os.getenv(key)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}

def _get_env_stripped(key: str) -> str:
    v = os.getenv(key)
    return v.strip() if v else ""

def _get_client_config() -> dict:
    login_customer_id = _get_env_stripped("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
    if not login_customer_id:
        raise RuntimeError("GOOGLE_ADS_LOGIN_CUSTOMER_ID fehlt in .env")

    client_config = {
        "developer_token": _get_env_stripped("GOOGLE_ADS_DEVELOPER_TOKEN"),
        "client_id": _get_env_stripped("GOOGLE_ADS_CLIENT_ID"),
        "client_secret": _get_env_stripped("GOOGLE_ADS_CLIENT_SECRET"),
        "refresh_token": _get_env_stripped("GOOGLE_ADS_REFRESH_TOKEN"),
        "login_customer_id": login_customer_id,
        "use_proto_plus": _get_env_bool("GOOGLE_ADS_USE_PROTO_PLUS", True),
    }

    missing = [k for k in ("developer_token", "client_id", "client_secret", "refresh_token") if not client_config.get(k)]
    if missing:
        raise RuntimeError("Fehlende .env-Werte: " + ", ".join(missing) + ". Bitte ergänzen und erneut starten.")

    return client_config


def _get_login_customer_id() -> str:
    return _get_env_stripped("GOOGLE_ADS_LOGIN_CUSTOMER_ID")


def _get_effective_customer_id(customer_id_override: str | None) -> str:
    login_customer_id = _get_login_customer_id()
    customer_id_env = _get_env_stripped("GOOGLE_ADS_CUSTOMER_ID")
    customer_id = (customer_id_override or "").strip() or customer_id_env or login_customer_id
    if not customer_id:
        raise RuntimeError("Customer ID ist leer. Bitte `GOOGLE_ADS_CUSTOMER_ID` setzen oder im UI auswählen.")
    return customer_id


def _get_ads_client() -> GoogleAdsClient:
    return GoogleAdsClient.load_from_dict(_get_client_config())


@st.cache_data(ttl=300)
def fetch_campaign_budget_links(customer_id_override: str | None) -> pd.DataFrame:
    """
    Liefert Mapping: campaign.id -> campaign_budget.resource_name (+ amount_micros).
    Achtung: Budgets können von mehreren Kampagnen geteilt werden.
    """
    customer_id = _get_effective_customer_id(customer_id_override)
    ads_client = _get_ads_client()
    ga_service = ads_client.get_service("GoogleAdsService")

    query = """
        SELECT
          campaign.id,
          campaign.name,
          campaign.campaign_budget,
          campaign_budget.resource_name,
          campaign_budget.amount_micros,
          campaign_budget.explicitly_shared
        FROM campaign
        WHERE campaign.status != REMOVED
    """.strip()

    rows: list[dict] = []
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cb = row.campaign_budget
            rows.append(
                {
                    "Kampagnen-ID": int(row.campaign.id),
                    "Kampagne": row.campaign.name,
                    "Budget Resource": cb.resource_name,
                    "Budget (Micros)": int(cb.amount_micros or 0),
                    "Budget (pro Tag)": (cb.amount_micros or 0) / 1_000_000.0,
                    "Budget Shared": bool(getattr(cb, "explicitly_shared", False)),
                }
            )

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.drop_duplicates(subset=["Kampagnen-ID"], keep="first")
    return df


def update_campaign_budget_amount(
    *,
    customer_id_override: str | None,
    budget_resource_name: str,
    new_amount: float,
) -> None:
    """
    Setzt das Tagesbudget (amount_micros) eines CampaignBudgets.
    Wichtig: Wenn dieses Budget von mehreren Kampagnen genutzt wird, betrifft es alle.
    """
    if new_amount <= 0:
        raise ValueError("Neues Budget muss > 0 sein.")

    customer_id = _get_effective_customer_id(customer_id_override)
    ads_client = _get_ads_client()
    budget_service = ads_client.get_service("CampaignBudgetService")

    budget_op = ads_client.get_type("CampaignBudgetOperation")
    budget_op.update.resource_name = budget_resource_name
    budget_op.update.amount_micros = int(round(new_amount * 1_000_000))
    budget_op.update_mask.CopyFrom(FieldMask(paths=["amount_micros"]))

    budget_service.mutate_campaign_budgets(customer_id=customer_id, operations=[budget_op])


@st.cache_data(ttl=120)
def fetch_search_terms(
    *,
    customer_id_override: str | None,
    campaign_id: int | None,
    start_date_iso: str,
    end_date_iso: str,
) -> pd.DataFrame:
    """
    Search terms im Zeitraum (falls vorhanden; abhängig von Campaign-Type & Privacy thresholds).
    """
    customer_id = _get_effective_customer_id(customer_id_override)
    ads_client = _get_ads_client()
    ga_service = ads_client.get_service("GoogleAdsService")

    campaign_filter = f"AND campaign.id = {int(campaign_id)}" if campaign_id else ""
    query = f"""
        SELECT
          campaign.id,
          campaign.name,
          ad_group.id,
          ad_group.name,
          search_term_view.search_term,
          metrics.impressions,
          metrics.clicks,
          metrics.ctr,
          metrics.cost_micros,
          metrics.conversions,
          metrics.conversions_value
        FROM search_term_view
        WHERE
          segments.date >= '{start_date_iso}'
          AND segments.date <= '{end_date_iso}'
          {campaign_filter}
        ORDER BY metrics.cost_micros DESC
    """.strip()

    rows: list[dict] = []
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cost = (row.metrics.cost_micros or 0) / 1_000_000.0
            clicks = row.metrics.clicks or 0
            impressions = row.metrics.impressions or 0
            ctr = row.metrics.ctr or 0.0
            conversions = row.metrics.conversions or 0
            conv_value = row.metrics.conversions_value or 0

            rows.append(
                {
                    "Kampagnen-ID": int(row.campaign.id),
                    "Kampagne": row.campaign.name,
                    "AdGroup-ID": int(row.ad_group.id) if getattr(row, "ad_group", None) else None,
                    "AdGroup": row.ad_group.name if getattr(row, "ad_group", None) else None,
                    "Suchbegriff": row.search_term_view.search_term,
                    "Impressions": impressions,
                    "Clicks": clicks,
                    "CTR (%)": round(ctr * 100.0, 2),
                    "Kosten": round(cost, 2),
                    "Conversions": conversions,
                    "Conv. Value": round(conv_value, 2),
                }
            )

    df = pd.DataFrame(rows)
    return df


def add_campaign_negative_keywords(
    *,
    customer_id_override: str | None,
    campaign_id: int,
    keywords: list[str],
    match_type: str,
) -> None:
    """
    Legt kampagnenweite Negative Keywords an (CampaignCriterion).
    match_type: "EXACT" | "PHRASE" | "BROAD"
    """
    if not keywords:
        return

    customer_id = _get_effective_customer_id(customer_id_override)
    ads_client = _get_ads_client()
    criterion_service = ads_client.get_service("CampaignCriterionService")

    match_type = match_type.strip().upper()
    if match_type not in {"EXACT", "PHRASE", "BROAD"}:
        raise ValueError("match_type muss EXACT/PHRASE/BROAD sein.")

    # Enum-Handling ist je nach google-ads Version leicht unterschiedlich.
    kmt_enum = ads_client.enums.KeywordMatchTypeEnum
    if hasattr(kmt_enum, "KeywordMatchType"):
        kmt_values = kmt_enum.KeywordMatchType
    else:
        kmt_values = kmt_enum

    match_value = getattr(kmt_values, match_type, None)
    if match_value is None:
        raise ValueError(f"Unbekannter MatchType: {match_type}")

    ops = []
    for kw in keywords:
        kw = (kw or "").strip()
        if not kw:
            continue

        op = ads_client.get_type("CampaignCriterionOperation")
        crit = op.create
        crit.campaign = ads_client.get_service("CampaignService").campaign_path(customer_id, str(int(campaign_id)))
        crit.negative = True
        crit.keyword.text = kw
        crit.keyword.match_type = match_value
        ops.append(op)

    if not ops:
        return

    criterion_service.mutate_campaign_criteria(customer_id=customer_id, operations=ops)


@st.cache_data(ttl=3600)
def fetch_accessible_client_accounts() -> pd.DataFrame:
    """
    Lädt Child-Accounts unter dem MCC (login_customer_id).
    """
    client_config = _get_client_config()
    login_customer_id = client_config["login_customer_id"]

    ads_client = GoogleAdsClient.load_from_dict(client_config)
    ga_service = ads_client.get_service("GoogleAdsService")

    query = """
        SELECT
          customer_client.id,
          customer_client.descriptive_name,
          customer_client.manager,
          customer_client.status,
          customer_client.level
        FROM customer_client
        WHERE customer_client.level <= 1
        ORDER BY customer_client.manager DESC, customer_client.descriptive_name
    """.strip()

    rows: list[dict] = []
    stream = ga_service.search_stream(customer_id=login_customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cc = row.customer_client
            rows.append(
                {
                    "Customer ID": str(cc.id),
                    "Name": cc.descriptive_name,
                    "Manager": bool(cc.manager),
                    "Status": cc.status.name if hasattr(cc.status, "name") else str(cc.status),
                    "Level": int(cc.level),
                }
            )

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.drop_duplicates(subset=["Customer ID"], keep="first")
    return df


@st.cache_data(ttl=30)
def fetch_campaign_kpis(
    start_date_iso: str,
    end_date_iso: str,
    only_serving: bool,
    only_enabled: bool,
    customer_id_override: str | None,
) -> pd.DataFrame:
    customer_id = _get_effective_customer_id(customer_id_override)

    client_config = _get_client_config()

    ads_client = GoogleAdsClient.load_from_dict(client_config)
    ga_service = ads_client.get_service("GoogleAdsService")

    # "Aktiv" robust definieren:
    # In vielen Konten existiert kein Primary-Status-Konstantenwert "SERVING".
    # Daher: aktiv = ELIGIBLE oder LIMITED.
    serving_filter = "AND campaign.primary_status IN (ELIGIBLE, LIMITED)" if only_serving else ""
    enabled_filter = "AND campaign.status = ENABLED" if only_enabled else ""
    query = f"""
        SELECT
          campaign.id,
          campaign.name,
          campaign.status,
          campaign.primary_status,
          campaign.advertising_channel_type,
          campaign.campaign_budget,
          metrics.impressions,
          metrics.clicks,
          metrics.ctr,
          metrics.cost_micros,
          metrics.conversions,
          metrics.conversions_value,
          metrics.all_conversions,
          metrics.all_conversions_value
        FROM campaign
        WHERE
          segments.date >= '{start_date_iso}'
          AND segments.date <= '{end_date_iso}'
          {serving_filter}
          {enabled_filter}
        ORDER BY metrics.cost_micros DESC
    """.strip()

    rows: list[dict] = []
    # search_stream iteriert serverseitig inkl. Pagination.
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cost = (row.metrics.cost_micros or 0) / 1_000_000.0
            clicks = row.metrics.clicks or 0
            impressions = row.metrics.impressions or 0
            conversions = row.metrics.conversions or 0
            conv_value = row.metrics.conversions_value or 0
            all_conversions = row.metrics.all_conversions or 0
            all_conv_value = row.metrics.all_conversions_value or 0
            ctr = row.metrics.ctr or 0.0

            avg_cpc = (cost / clicks) if clicks else None
            roas = (conv_value / cost) if cost else None
            all_roas = (all_conv_value / cost) if cost else None
            cpa = (cost / conversions) if conversions else None
            all_cpa = (cost / all_conversions) if all_conversions else None
            conv_rate = (conversions / clicks) if clicks else None
            all_conv_rate = (all_conversions / clicks) if clicks else None

            rows.append(
                {
                    "Kampagne": row.campaign.name,
                    "Kampagnen-ID": row.campaign.id,
                    "Channel": row.campaign.advertising_channel_type.name
                    if hasattr(row.campaign.advertising_channel_type, "name")
                    else str(row.campaign.advertising_channel_type),
                    "Budget Resource": row.campaign.campaign_budget,
                    "Status": row.campaign.status.name
                    if hasattr(row.campaign.status, "name")
                    else str(row.campaign.status),
                    "Primary Status": row.campaign.primary_status.name
                    if hasattr(row.campaign.primary_status, "name")
                    else str(row.campaign.primary_status),
                    "Impressions": impressions,
                    "Clicks": clicks,
                    "CTR (%)": round(ctr * 100.0, 2),
                    "Kosten (in Kontowährung)": round(cost, 2),
                    "Conversions": conversions,
                    "Conversion Value": round(conv_value, 2),
                    "All Conversions": all_conversions,
                    "All Conversion Value": round(all_conv_value, 2),
                    "Avg CPC": round(avg_cpc, 2) if avg_cpc is not None else None,
                    "ROAS": round(roas, 2) if roas is not None else None,
                    "All ROAS": round(all_roas, 2) if all_roas is not None else None,
                    "CPA": round(cpa, 2) if cpa is not None else None,
                    "All CPA": round(all_cpa, 2) if all_cpa is not None else None,
                    "Conv Rate (%)": round(conv_rate * 100.0, 2) if conv_rate is not None else None,
                    "All Conv Rate (%)": round(all_conv_rate * 100.0, 2) if all_conv_rate is not None else None,
                }
            )

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(by=["Kosten (in Kontowährung)", "Clicks", "Impressions"], ascending=False, kind="stable")
    return df


@st.cache_data(ttl=60)
def fetch_campaign_details(
    campaign_id: int,
    start_date_iso: str,
    end_date_iso: str,
    only_serving: bool,
    only_enabled: bool,
    customer_id_override: str | None,
) -> dict:
    customer_id = _get_effective_customer_id(customer_id_override)

    client_config = _get_client_config()

    ads_client = GoogleAdsClient.load_from_dict(client_config)
    ga_service = ads_client.get_service("GoogleAdsService")

    serving_filter = "AND campaign.primary_status IN (ELIGIBLE, LIMITED)" if only_serving else ""
    enabled_filter = "AND campaign.status = ENABLED" if only_enabled else ""
    query = f"""
        SELECT
          campaign.id,
          campaign.name,
          campaign.status,
          campaign.primary_status,
          campaign.advertising_channel_type,
          campaign.bidding_strategy_type,
          campaign.campaign_budget,
          campaign_budget.amount_micros,
          campaign_budget.explicitly_shared,
          metrics.impressions,
          metrics.clicks,
          metrics.ctr,
          metrics.cost_micros,
          metrics.conversions,
          metrics.conversions_value,
          metrics.all_conversions,
          metrics.all_conversions_value
        FROM campaign
        WHERE
          campaign.id = {campaign_id}
          AND segments.date >= '{start_date_iso}'
          AND segments.date <= '{end_date_iso}'
          {serving_filter}
          {enabled_filter}
        LIMIT 1
    """.strip()

    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cost = (row.metrics.cost_micros or 0) / 1_000_000.0
            clicks = row.metrics.clicks or 0
            impressions = row.metrics.impressions or 0
            conversions = row.metrics.conversions or 0
            conv_value = row.metrics.conversions_value or 0
            all_conversions = row.metrics.all_conversions or 0
            all_conv_value = row.metrics.all_conversions_value or 0
            ctr = row.metrics.ctr or 0.0

            avg_cpc = (cost / clicks) if clicks else None
            roas = (conv_value / cost) if cost else None
            all_roas = (all_conv_value / cost) if cost else None
            cpa = (cost / conversions) if conversions else None
            all_cpa = (cost / all_conversions) if all_conversions else None
            conv_rate = (conversions / clicks) if clicks else None
            all_conv_rate = (all_conversions / clicks) if clicks else None

            return {
                "Kampagnen-ID": row.campaign.id,
                "Kampagne": row.campaign.name,
                "Status": row.campaign.status.name if hasattr(row.campaign.status, "name") else str(row.campaign.status),
                "Primary Status": row.campaign.primary_status.name
                if hasattr(row.campaign.primary_status, "name")
                else str(row.campaign.primary_status),
                "Channel": row.campaign.advertising_channel_type.name
                if hasattr(row.campaign.advertising_channel_type, "name")
                else str(row.campaign.advertising_channel_type),
                "Bidding Strategy Type": row.campaign.bidding_strategy_type.name
                if hasattr(row.campaign.bidding_strategy_type, "name")
                else str(row.campaign.bidding_strategy_type),
                "Budget Resource": row.campaign.campaign_budget,
                "Budget (pro Tag)": (row.campaign_budget.amount_micros or 0) / 1_000_000.0,
                "Budget Shared": bool(getattr(row.campaign_budget, "explicitly_shared", False)),
                "Impressions": impressions,
                "Clicks": clicks,
                "CTR (%)": round(ctr * 100.0, 2),
                "Kosten (in Kontowährung)": round(cost, 2),
                "Conversions": conversions,
                "Conversion Value": round(conv_value, 2),
                "All Conversions": all_conversions,
                "All Conversion Value": round(all_conv_value, 2),
                "Avg CPC": round(avg_cpc, 2) if avg_cpc is not None else None,
                "ROAS": round(roas, 2) if roas is not None else None,
                "All ROAS": round(all_roas, 2) if all_roas is not None else None,
                "CPA": round(cpa, 2) if cpa is not None else None,
                "All CPA": round(all_cpa, 2) if all_cpa is not None else None,
                "Conv Rate (%)": round(conv_rate * 100.0, 2) if conv_rate is not None else None,
                "All Conv Rate (%)": round(all_conv_rate * 100.0, 2) if all_conv_rate is not None else None,
                "Zeitraum Start": start_date_iso,
                "Zeitraum Ende": end_date_iso,
            }

    return {}


@st.cache_data(ttl=180)
def fetch_campaign_daily(
    campaign_id: int,
    start_date_iso: str,
    end_date_iso: str,
    only_serving: bool,
    only_enabled: bool,
    customer_id_override: str | None,
) -> pd.DataFrame:
    customer_id = _get_effective_customer_id(customer_id_override)

    client_config = _get_client_config()
    ads_client = GoogleAdsClient.load_from_dict(client_config)
    ga_service = ads_client.get_service("GoogleAdsService")

    serving_filter = "AND campaign.primary_status IN (ELIGIBLE, LIMITED)" if only_serving else ""
    enabled_filter = "AND campaign.status = ENABLED" if only_enabled else ""

    query = f"""
        SELECT
          segments.date,
          metrics.impressions,
          metrics.clicks,
          metrics.ctr,
          metrics.cost_micros,
          metrics.conversions,
          metrics.conversions_value,
          metrics.all_conversions,
          metrics.all_conversions_value
        FROM campaign
        WHERE
          campaign.id = {campaign_id}
          AND segments.date >= '{start_date_iso}'
          AND segments.date <= '{end_date_iso}'
          {serving_filter}
          {enabled_filter}
        ORDER BY segments.date ASC
    """.strip()

    rows: list[dict] = []
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cost = (row.metrics.cost_micros or 0) / 1_000_000.0
            clicks = row.metrics.clicks or 0
            impressions = row.metrics.impressions or 0
            conversions = row.metrics.conversions or 0
            conv_value = row.metrics.conversions_value or 0
            all_conversions = row.metrics.all_conversions or 0
            all_conv_value = row.metrics.all_conversions_value or 0
            ctr = row.metrics.ctr or 0.0

            rows.append(
                {
                    "Datum": row.segments.date.isoformat(),
                    "Impressions": impressions,
                    "Clicks": clicks,
                    "CTR (%)": round(ctr * 100.0, 2),
                    "Kosten (in Kontowährung)": round(cost, 2),
                    "Conversions": conversions,
                    "Conversion Value": round(conv_value, 2),
                    "All Conversions": all_conversions,
                    "All Conversion Value": round(all_conv_value, 2),
                }
            )

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(by=["Datum"], ascending=True)
    return df


def main() -> None:
    st.set_page_config(page_title="Google Ads Dashboard", layout="wide")
    st.title("Google Ads Dashboard (Kampagnen + Performance, Near‑Realtime)")

    st.sidebar.header("Live-Ansicht")
    refresh_sec = st.sidebar.number_input("Auto-Refresh (Sekunden)", min_value=10, max_value=600, value=60, step=10)
    st.sidebar.caption("Hinweis: Google Ads Daten sind typischerweise mit Verzögerung (Minuten/Stunden).")

    if int(refresh_sec) > 0:
        st_autorefresh(interval=int(refresh_sec) * 1000, key="autorefresh")

    st.sidebar.header("Zeitraum")
    today = date.today()
    range_mode = st.sidebar.radio("Zeitraum-Modus", ["Letzte X Tage", "Benutzerdefiniert"], index=0)
    if range_mode == "Letzte X Tage":
        days = st.sidebar.number_input("Letzte X Tage (inkl. heute)", min_value=1, max_value=365, value=7, step=1)
        end_date = today
        start_date = end_date - timedelta(days=max(1, int(days)) - 1)
        start_date_iso = start_date.isoformat()
        end_date_iso = end_date.isoformat()
    else:
        default_start = today - timedelta(days=6)
        start_date_input = st.sidebar.date_input("Start (inkl.)", value=default_start)
        end_date_input = st.sidebar.date_input("Ende (inkl.)", value=today)
        if end_date_input < start_date_input:
            st.sidebar.error("Ende muss >= Start sein.")
            st.stop()
        start_date_iso = start_date_input.isoformat()
        end_date_iso = end_date_input.isoformat()

    st.sidebar.header("Filter")
    st.sidebar.caption("Standard: nur aktive Kampagnen anzeigen.")
    only_enabled = st.sidebar.checkbox("Nur campaign.status = ENABLED", value=True)
    only_serving = st.sidebar.checkbox("Nur primary_status in (ELIGIBLE, LIMITED)", value=True)
    st.sidebar.caption("Wenn dein `LOGIN_CUSTOMER_ID` ein MCC ist, musst du für KPIs einen Client‑Account auswählen.")

    customer_id_default = _get_env_stripped("GOOGLE_ADS_CUSTOMER_ID") or _get_env_stripped("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
    customer_id_override = st.sidebar.text_input(
        "Customer ID (ohne Bindestriche)",
        value=customer_id_default,
        help="Tipp: Bei MCC hier die Client Customer ID eintragen (nicht die MCC/Login-ID).",
    ).strip() or None

    with st.sidebar.expander("Account aus MCC-Liste wählen", expanded=False):
        try:
            clients_df = fetch_accessible_client_accounts()
        except Exception as e:
            st.warning(f"Account-Liste konnte nicht geladen werden: {e}")
            clients_df = pd.DataFrame()

        if not clients_df.empty:
            selectable = clients_df[clients_df["Manager"] == False]  # noqa: E712
            if selectable.empty:
                st.info("Keine Client-Accounts gefunden (nur Manager-Accounts sichtbar).")
            else:
                options = {
                    f'{r["Name"]} ({r["Customer ID"]})': r["Customer ID"]
                    for _, r in selectable.iterrows()
                }
                choice = st.selectbox("Client-Account", options=list(options.keys()))
                customer_id_override = options[choice]
                st.caption("Diese Auswahl überschreibt das Feld oben.")
        else:
            st.info("Keine Accounts gefunden oder keine Berechtigung.")

    st.sidebar.divider()
    page = st.sidebar.radio("Seite", ["Kampagnen", "Suchbegriffe & Ausschlüsse"], index=0)

    if page == "Suchbegriffe & Ausschlüsse":
        st.subheader("Suchbegriffe je Kampagne (im Zeitraum) + Ausschließen")
        st.caption(
            "Hinweis: Suchbegriffe sind nicht immer verfügbar (Privacy thresholds / Kampagnentyp). "
            "Ausschlüsse werden als **Negative Keywords** auf Kampagnenebene gespeichert."
        )

        # Kampagnen-Auswahl (für Search-Terms)
        try:
            active_df = fetch_campaign_kpis(
                start_date_iso=start_date_iso,
                end_date_iso=end_date_iso,
                only_serving=only_serving,
                only_enabled=only_enabled,
                customer_id_override=customer_id_override,
            )
        except Exception as e:
            st.error(f"Konnte Kampagnenliste nicht laden: {e}")
            st.stop()

        if active_df.empty:
            st.info("Keine Kampagnen im Filter gefunden.")
            return

        campaigns = (
            active_df[["Kampagnen-ID", "Kampagne"]]
            .drop_duplicates()
            .sort_values(by=["Kampagne"], ascending=True, kind="stable")
        )
        options = {f'{r["Kampagne"]} ({int(r["Kampagnen-ID"])})': int(r["Kampagnen-ID"]) for _, r in campaigns.iterrows()}
        chosen_campaign_label = st.selectbox("Kampagne", options=list(options.keys()), index=0)
        chosen_campaign_id = options[chosen_campaign_label]

        terms_df = pd.DataFrame()
        try:
            terms_df = fetch_search_terms(
                customer_id_override=customer_id_override,
                campaign_id=chosen_campaign_id,
                start_date_iso=start_date_iso,
                end_date_iso=end_date_iso,
            )
        except GoogleAdsException as e:
            st.error(f"Google Ads API Fehler (Suchbegriffe): {e}")
            st.stop()
        except Exception as e:
            st.error(f"Fehler (Suchbegriffe): {e}")
            st.stop()

        if terms_df.empty:
            st.warning("Keine Suchbegriffe gefunden (für Zeitraum/Kampagne).")
            return

        st.dataframe(terms_df, use_container_width=True, hide_index=True)

        st.divider()
        st.subheader("Suchbegriffe ausschließen")
        st.caption("Wähle Suchbegriffe aus der Liste aus oder tippe sie manuell ein.")

        top_terms = (
            terms_df[["Suchbegriff", "Kosten", "Clicks", "Impressions"]]
            .dropna(subset=["Suchbegriff"])
            .drop_duplicates(subset=["Suchbegriff"])
            .sort_values(by=["Kosten", "Clicks", "Impressions"], ascending=False, kind="stable")
        )
        term_options = top_terms["Suchbegriff"].astype(str).tolist()

        with st.form("negatives_form"):
            selected_terms = st.multiselect("Aus Suchbegriffen auswählen", options=term_options, default=[])
            manual = st.text_area("Manuell (1 Begriff pro Zeile)", value="", height=100)
            match_type = st.selectbox("Match Type", options=["PHRASE", "EXACT", "BROAD"], index=0)
            confirm = st.checkbox(
                "Ich bestätige: Diese Ausschlüsse werden auf Kampagnenebene in Google Ads gespeichert.",
                value=False,
            )
            submit = st.form_submit_button("Ausgewählte Begriffe ausschließen (Google Ads)")

        if submit:
            if not confirm:
                st.error("Bitte bestätigen, bevor gespeichert wird.")
                st.stop()

            manual_terms = [line.strip() for line in (manual or "").splitlines() if line.strip()]
            keywords = list(dict.fromkeys([*selected_terms, *manual_terms]))
            if not keywords:
                st.error("Bitte mindestens einen Begriff auswählen oder eingeben.")
                st.stop()

            try:
                add_campaign_negative_keywords(
                    customer_id_override=customer_id_override,
                    campaign_id=int(chosen_campaign_id),
                    keywords=keywords,
                    match_type=str(match_type),
                )
                st.success(f"{len(keywords)} Negative Keywords wurden in Google Ads gespeichert.")
                st.cache_data.clear()
                st.rerun()
            except GoogleAdsException as e:
                st.error(f"Google Ads API Fehler (Ausschließen): {e}")
            except Exception as e:
                st.error(f"Fehler (Ausschließen): {e}")

        return

    try:
        df = fetch_campaign_kpis(
            start_date_iso=start_date_iso,
            end_date_iso=end_date_iso,
            only_serving=only_serving,
            only_enabled=only_enabled,
            customer_id_override=customer_id_override,
        )
    except GoogleAdsException as e:
        msg = str(e)
        if "REQUESTED_METRICS_FOR_MANAGER" in msg:
            st.error(
                "Du fragst KPIs für einen **Manager/MCC Account** ab. "
                "Bitte wähle im Sidebar einen **Client‑Account** (Customer ID) oder setze `GOOGLE_ADS_CUSTOMER_ID` in `.env` auf die Client‑ID."
            )
        else:
            st.error(f"Fehler beim Abruf: {e}")
        st.stop()
    except Exception as e:
        st.error(f"Fehler beim Abruf: {e}")
        st.stop()

    now = datetime.now(timezone.utc).astimezone()
    st.caption(f"Letztes Update: {now:%Y-%m-%d %H:%M:%S %Z}")

    if df.empty:
        st.warning("Keine Kampagnendaten gefunden (im Zeitraum evtl. keine Auslieferung oder keine Berechtigung).")
        return

    st.dataframe(df, use_container_width=True, hide_index=True)

    # Summen (optional, aber nützlich)
    total_cost = float(df["Kosten (in Kontowährung)"].fillna(0).sum())
    total_clicks = int(df["Clicks"].fillna(0).sum())
    total_impr = int(df["Impressions"].fillna(0).sum())
    total_conv = float(df["Conversions"].fillna(0).sum())
    total_val = float(df["Conversion Value"].fillna(0).sum())

    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("Gesamtkosten", f"{total_cost:.2f}")
    col2.metric("Gesamt Klicks", f"{total_clicks}")
    col3.metric("Gesamt Impressions", f"{total_impr}")
    col4.metric("Gesamt Conversions", f"{total_conv}")
    col5.metric("Gesamt Conversion Value", f"{total_val:.2f}")

    st.divider()
    st.subheader("Budgets ändern (übernimmt Änderung direkt in Google Ads)")
    st.caption(
        "Wichtig: Budgets können geteilt sein. Wenn mehrere Kampagnen dasselbe Budget nutzen, änderst du damit alle."
    )

    try:
        budget_links = fetch_campaign_budget_links(customer_id_override=customer_id_override)
    except Exception as e:
        st.warning(f"Budget-Mapping konnte nicht geladen werden: {e}")
        budget_links = pd.DataFrame()

    if not budget_links.empty:
        selectable_campaigns = budget_links[["Kampagnen-ID", "Kampagne", "Budget (pro Tag)", "Budget Resource"]].copy()
        selectable_campaigns["Option"] = selectable_campaigns.apply(
            lambda r: f'{r["Kampagne"]} ({int(r["Kampagnen-ID"])}) - Budget {float(r["Budget (pro Tag)"]):.2f}',
            axis=1,
        )

        with st.form("budget_update_form"):
            chosen = st.multiselect(
                "Kampagnen auswählen",
                options=list(selectable_campaigns["Option"]),
                default=[],
            )
            new_budget = st.number_input("Neues Tagesbudget (Kontowährung)", min_value=0.01, value=10.0, step=1.0)
            confirm_shared = st.checkbox(
                "Ich verstehe: Wenn Budgets geteilt sind, betrifft es mehrere Kampagnen.",
                value=False,
            )
            submitted = st.form_submit_button("Budget jetzt in Google Ads setzen")

        if submitted:
            if not chosen:
                st.error("Bitte mindestens eine Kampagne auswählen.")
                st.stop()
            if not confirm_shared:
                st.error("Bitte die Bestätigung aktivieren (Shared Budgets).")
                st.stop()

            chosen_rows = selectable_campaigns[selectable_campaigns["Option"].isin(chosen)]
            budget_resources = chosen_rows["Budget Resource"].dropna().unique().tolist()
            if len(budget_resources) == 0:
                st.error("Konnte kein Budget für die Auswahl finden.")
                st.stop()

            if len(budget_resources) > 1:
                st.warning(
                    f"Auswahl umfasst {len(budget_resources)} unterschiedliche Budgets. "
                    "Es wird jedes betroffene Budget auf den gleichen Wert gesetzt."
                )

            try:
                for brn in budget_resources:
                    update_campaign_budget_amount(
                        customer_id_override=customer_id_override,
                        budget_resource_name=str(brn),
                        new_amount=float(new_budget),
                    )
                st.success("Budget-Änderung wurde an Google Ads übertragen.")
                st.cache_data.clear()
                st.rerun()
            except GoogleAdsException as e:
                st.error(f"Google Ads API Fehler beim Budget-Update: {e}")
            except Exception as e:
                st.error(f"Fehler beim Budget-Update: {e}")
    else:
        st.info("Keine Budgetdaten verfügbar (oder keine Berechtigung).")

    st.divider()
    st.subheader("Kampagnendetails (aufklappbar)")
    selectable = df[["Kampagnen-ID", "Kampagne", "Kosten (in Kontowährung)"]].copy()
    selectable["Option"] = selectable.apply(
        lambda r: f'{r["Kampagne"]} ({int(r["Kampagnen-ID"])}) - {r["Kosten (in Kontowährung)"]:.2f}',
        axis=1,
    )
    selected_campaign_id = None
    if len(selectable) > 0:
        selected_option = st.selectbox("Kampagne wählen", options=list(selectable["Option"]), index=0)
        selected_campaign_id = int(selectable.loc[selectable["Option"] == selected_option, "Kampagnen-ID"].iloc[0])
    else:
        st.info("Keine Kampagnen vorhanden.")

    show_daily = st.checkbox("Tageswerte für diese Kampagne anzeigen", value=False)

    with st.expander("Details anzeigen", expanded=True):
        if selected_campaign_id is None:
            st.info("Keine Kampagne verfügbar.")
        else:
            details = fetch_campaign_details(
                campaign_id=selected_campaign_id,
                start_date_iso=start_date_iso,
                end_date_iso=end_date_iso,
                only_serving=only_serving,
                only_enabled=only_enabled,
                customer_id_override=customer_id_override,
            )
            if not details:
                st.warning("Keine Details gefunden.")
            else:
                st.json(details)

            if show_daily:
                daily_df = fetch_campaign_daily(
                    campaign_id=selected_campaign_id,
                    start_date_iso=start_date_iso,
                    end_date_iso=end_date_iso,
                    only_serving=only_serving,
                    only_enabled=only_enabled,
                    customer_id_override=customer_id_override,
                )
                if daily_df.empty:
                    st.warning("Keine Tageswerte gefunden (für den Zeitraum).")
                else:
                    st.dataframe(daily_df, use_container_width=True, hide_index=True)


if __name__ == "__main__":
    main()

