"""SolarSense web app (Streamlit) - a friendly interface on top of the same
modules the console version uses.

Run from the repository root:  streamlit run src/app.py
"""
from itertools import count

import pandas as pd
import streamlit as st

from analysis import AnalysisDataError, hourly_dataframe
from appliances import (ConstantLoadAppliance, CyclingAppliance, Household,
                        load_appliance_table)
from config import APPLIANCE_CSV, CITIES
from report import build_report_text
from solar_estimator import SolarDataError, SolarEstimator
from solar_predictor import PredictionDataError, SolarPredictor
from text_match import ApplianceMatcher, parse_appliance_text
from visualization import monthly_demand_kwh
from weather import WeatherClient, WeatherDataError

st.set_page_config(page_title="SolarSense", page_icon="☀️", layout="wide")


# ---------------------------------------------------------------- data helpers
@st.cache_resource
def get_table():
    """Load the appliance table once and build the text matcher."""
    table = load_appliance_table(APPLIANCE_CSV)
    return table, ApplianceMatcher(table)


@st.cache_data(ttl=3600, show_spinner="Loading weather data...")
def get_history(city):
    """Return (hourly weather dict, where it came from) for one city."""
    client = WeatherClient(city)
    return client.fetch_history(), client.last_source


@st.cache_data(ttl=1800, show_spinner="Loading forecast...")
def get_forecast(city):
    client = WeatherClient(city)
    return client.fetch_forecast(), client.last_source


@st.cache_resource(show_spinner="Training the forecast models...")
def get_predictor(city):
    """Train the radiation models once per city."""
    hourly, _ = get_history(city)
    predictor = SolarPredictor(hourly_dataframe(hourly))
    predictor.train()
    return predictor


# ----------------------------------------------------------- appliance helpers
def spec_from_row(row, hours, quantity):
    """Turn one appliance-table row into a small dict we keep in session state."""
    return {"id": next(ID_COUNTER), "name": row["name"], "watts": row["watts"],
            "kind": row["kind"], "duty": row["duty_cycle"],
            "hours": row["default_hours"] if hours is None else hours,
            "qty": quantity}


def build_appliance(spec):
    """Create the right Appliance subclass (this also validates the values)."""
    if spec["kind"] == "cycling":
        return CyclingAppliance(spec["name"], spec["watts"], spec["hours"], spec["duty"])
    return ConstantLoadAppliance(spec["name"], spec["watts"], spec["hours"])


def build_household(city, items):
    household = Household(city)
    for spec in items:
        household.add_appliance(build_appliance(spec), spec["qty"])
    return household


if "id_counter" not in st.session_state:
    st.session_state.id_counter = count(1)
    st.session_state["appliance_list"] = []
ID_COUNTER = st.session_state.id_counter
items = st.session_state["appliance_list"]

# --------------------------------------------------------------------- sidebar
st.sidebar.header("Settings")
city = st.sidebar.selectbox("City", list(CITIES))
panel_wattage = st.sidebar.number_input("Panel size (W)", 100, 800, 550, step=10)
performance_ratio = st.sidebar.slider(
    "System efficiency", 0.60, 0.95, 0.82,
    help="Share of the sunlight energy that ends up as usable electricity.")
capacity_margin = st.sidebar.slider(
    "Safety margin", 1.0, 1.5, 1.10, help="Extra capacity added on top of the minimum.")
st.sidebar.subheader("Money (placeholders - use your own numbers)")
tariff = st.sidebar.number_input(
    "Electricity price (PKR per kWh)", 1.0, 500.0, 50.0, step=1.0,
    help="Use the average rate on your own electricity bill.")
cost_per_kwp = st.sidebar.number_input(
    "Installed cost (PKR per kWp)", 10_000, 1_000_000, 150_000, step=5_000,
    help="Replace with a real installer quote. Assumed to include inverter and installation.")

st.title("☀️ SolarSense")
st.caption("Tell us what runs in your home, and get a solar system size for your city.")

try:
    table, matcher = get_table()
except FileNotFoundError:
    st.error(f"Cannot find the appliance table at {APPLIANCE_CSV}.")
    st.stop()

tab_home, tab_plan, tab_forecast = st.tabs(
    ["1. Your home", "2. Solar plan", "3. Tomorrow's sunshine"])

# ------------------------------------------------------------------ tab 1: home
with tab_home:
    mode = st.radio("Add appliances", ["Pick from the list", "Describe in words",
                                       "Custom appliance"], horizontal=True)
    if mode == "Pick from the list":
        rows = sorted(table.values(), key=lambda r: r["name"])
        c1, c2, c3, c4 = st.columns([3, 1, 1, 1])
        row = c1.selectbox("Appliance", rows,
                           format_func=lambda r: f"{r['name']} ({r['watts']:g} W)")
        qty = c2.number_input("How many", 1, 50, 1)
        hours = c3.number_input("Hours/day", 0.0, 24.0, float(row["default_hours"]),
                                step=0.5, key=f"hours_{row['key']}")
        c4.write("")
        if c4.button("Add", use_container_width=True):
            items.append(spec_from_row(row, hours, int(qty)))
    elif mode == "Describe in words":
        with st.form("words"):
            text = st.text_input("Example: 2 ACs 8 hours, 4 fans, fridge")
            submitted = st.form_submit_button("Add")
        if submitted and text.strip():
            for found in parse_appliance_text(text, matcher):
                if found.get("error"):
                    st.warning(f"Skipped '{found['original']}': {found['error']}")
                elif found.get("ambiguous_ac"):
                    st.warning(f"'{found['original']}': please add the AC from the list "
                               "so you can choose its tonnage.")
                elif found["row"] is None:
                    st.warning(f"Could not recognise '{found['original']}'. "
                               "Try the list or a custom appliance.")
                else:
                    items.append(spec_from_row(found["row"], found["hours"], found["quantity"]))
                    st.success(f"Understood '{found['original']}' as "
                               f"{found['quantity']} x {found['row']['name']}.")
    else:
        with st.form("custom"):
            c1, c2, c3 = st.columns(3)
            name = c1.text_input("Name")
            watts = c2.number_input("Power (W)", 1.0, 100_000.0, 100.0)
            hours = c3.number_input("Hours/day", 0.0, 24.0, 4.0, step=0.5)
            c4, c5, c6 = st.columns(3)
            qty = c4.number_input("How many", 1, 50, 1)
            kind = c5.selectbox("Load type", ["constant", "cycling"])
            duty = c6.number_input("Duty cycle (cycling only)", 0.05, 1.0, 0.5)
            submitted = st.form_submit_button("Add")
        if submitted:
            spec = {"id": next(ID_COUNTER), "name": name.strip(), "watts": watts,
                    "kind": kind, "duty": duty, "hours": hours, "qty": int(qty)}
            try:
                build_appliance(spec)
                items.append(spec)
            except ValueError as error:
                st.error(f"Could not add the appliance: {error}")

    st.subheader("Your appliances")
    if not items:
        st.info("No appliances yet. Add some above.")
    for spec in list(items):
        c1, c2, c3, c4, c5 = st.columns([3, 1, 1, 1, 1])
        c1.write(f"**{spec['name']}** ({spec['watts']:g} W)")
        spec["qty"] = int(c2.number_input("Qty", 1, 50, spec["qty"],
                                          key=f"qty_{spec['id']}", label_visibility="collapsed"))
        spec["hours"] = c3.number_input("Hours", 0.0, 24.0, float(spec["hours"]), step=0.5,
                                        key=f"hrs_{spec['id']}", label_visibility="collapsed")
        c4.write(f"{spec['qty'] * build_appliance(spec).daily_kwh():.2f} kWh/day")
        if c5.button("Remove", key=f"del_{spec['id']}"):
            items.remove(spec)
            st.rerun()

household = build_household(city, items)
daily_kwh = household.total_daily_kwh() if items else 0.0
with tab_home:
    if items:
        st.metric("Total daily use", f"{daily_kwh:.2f} kWh")
        breakdown = pd.Series({s["name"]: s["qty"] * build_appliance(s).daily_kwh()
                               for s in items}).groupby(level=0).sum()
        st.bar_chart(breakdown, y_label="kWh per day")

# ------------------------------------------------------------------- tab 2: plan
estimate = None
with tab_plan:
    if not items:
        st.info("Add your appliances in the first tab to see a recommendation.")
    else:
        try:
            hourly, source = get_history(city)
            estimator = SolarEstimator(hourly, panel_wattage, performance_ratio, capacity_margin)
            estimate = estimator.recommend_size(daily_kwh)
        except (WeatherDataError, SolarDataError) as error:
            st.error(f"Could not make an estimate: {error}")

    if estimate:
        monthly = estimate["monthly_output_kwh"]
        demand = {m: monthly_demand_kwh(daily_kwh, m) for m in monthly}
        cost = estimate["capacity_kwp"] * cost_per_kwp
        # Savings only for energy used at home (no payment for exported power assumed).
        yearly_savings = sum(min(monthly[m], demand[m]) for m in monthly) * tariff
        payback = cost / yearly_savings if yearly_savings > 0 else float("inf")

        a, b, c, d = st.columns(4)
        a.metric("System size", f"{estimate['capacity_kwp']:.2f} kWp")
        b.metric("Panels", f"{estimate['panel_count']} x {estimate['panel_wattage']:g} W")
        c.metric("Inverter", f"about {estimate['inverter_kw']:.1f} kVA")
        d.metric("Daily use", f"{daily_kwh:.1f} kWh")
        e, f, g = st.columns(3)
        e.metric("Estimated cost", f"PKR {cost:,.0f}")
        f.metric("Savings per year", f"PKR {yearly_savings:,.0f}")
        g.metric("Payback time", "n/a" if payback == float("inf") else f"{payback:.1f} years")

        chart = pd.DataFrame({"Solar generation (kWh)": monthly,
                              "Household demand (kWh)": demand})
        st.subheader("Monthly generation vs demand")
        st.bar_chart(chart, stack=False)
        st.caption(f"Sized for the weakest month ({estimate['worst_month']}). "
                   f"Weather data: Open-Meteo.com ({source}).")

        lines = [f"City: {city}", f"Daily household consumption: {daily_kwh:.2f} kWh",
                 f"Recommended system: {estimate['capacity_kwp']:.2f} kWp "
                 f"({estimate['panel_count']} x {estimate['panel_wattage']:g} W panels)",
                 f"Suggested inverter: about {estimate['inverter_kw']:.1f} kVA",
                 f"Assumed cost: PKR {cost_per_kwp:,.0f} per kWp -> PKR {cost:,.0f}",
                 f"Assumed electricity price: PKR {tariff:g} per kWh "
                 f"-> savings about PKR {yearly_savings:,.0f} per year",
                 "", "Estimated monthly generation:"]
        lines += [f"  {m}: {monthly[m]:.1f} kWh (demand {demand[m]:.1f} kWh)" for m in monthly]
        st.download_button("Download report (TXT)", build_report_text(household, lines),
                           file_name="solarsense_report.txt")

        with st.expander("Assumptions and limits"):
            st.write("- All numbers are estimates for planning, not engineering advice.\n"
                     "- Prices and electricity rates are placeholders; use your own bill and quotes.\n"
                     "- Savings assume you are not paid for electricity sent back to the grid.\n"
                     "- Shading, roof space, battery and orientation need an installer's survey.")

# ---------------------------------------------------------------- tab 3: forecast
with tab_forecast:
    st.write("A machine-learning model (trained on a year of weather history) predicts "
             "tomorrow's total sunshine from the weather forecast.")
    if st.button("Predict tomorrow"):
        try:
            predictor = get_predictor(city)
            forecast, f_source = get_forecast(city)
            name, radiation = predictor.predict_from_forecast(hourly_dataframe(forecast))
            st.metric("Tomorrow's sunshine", f"{radiation:.2f} kWh/m²",
                      help=f"{name} model, forecast source: {f_source}")
            if estimate:
                output = radiation * estimate["capacity_kwp"] * performance_ratio
                st.metric("Estimated output of your system", f"{output:.1f} kWh",
                          delta=f"{output - daily_kwh:+.1f} kWh vs daily use")
            table_rows = {n: {k: v for k, v in m.items() if k != "predictions"}
                          for n, m in predictor.results.items()}
            st.caption("How well each model did on months it had not seen (lower error is better):")
            st.dataframe(pd.DataFrame(table_rows).T.round(3))
        except (WeatherDataError, AnalysisDataError, PredictionDataError) as error:
            st.error(f"Forecast unavailable: {error}")
