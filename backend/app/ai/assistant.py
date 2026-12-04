"""Route chat questions to SpendWise calculations using the signed-in user's data."""
import calendar
import re
from datetime import date

import pandas as pd

from app.analytics import core as analytics
from app.simulation import engine as simulation

ALIASES = {
    "grocery": "Groceries",
    "groceries": "Groceries",
    "food": "Dining",
    "dining": "Dining",
    "transport": "Transport",
    "transportation": "Transport",
    "shopping": "Shopping",
    "entertainment": "Entertainment",
    "utilities": "Utilities",
    "utility": "Utilities",
    "health": "Health",
    "healthcare": "Health",
    "housing": "Housing",
    "education": "Education",
    "travel": "Travel",
    "subscription": "Subscriptions",
    "subscriptions": "Subscriptions",
}


MONTH_NUMBERS = {
    name.lower(): number
    for number in range(1, 13)
    for name in (calendar.month_name[number], calendar.month_abbr[number])
}
MONTH_NUMBERS["sept"] = 9
MONTH_NAMES = "|".join(sorted(MONTH_NUMBERS, key=len, reverse=True))
MONTH_EXPRESSION = re.compile(
    rf"\b(?:(?P<relative>this|last) month|(?P<name>{MONTH_NAMES})\b\.?"
    rf"(?:[ ,]+(?P<year>\d{{4}})\b)?)", re.I
)


def mentions(question, name):
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", question, re.I) is not None


def category_for(question, df):
    names = sorted(df["category"].dropna().unique(), key=len, reverse=True)
    for name in names:
        if mentions(question, name):
            return name
    for word, category in ALIASES.items():
        if mentions(question, word):
            return next((n for n in names if n.casefold() == category.casefold()), category)
    return None


def classify_intent(question, category=None):
    q = question.lower()
    if re.search(r"what if|simulate|scenario|if i (reduce|cut|save|spend)", q):
        return "simulate"
    if re.search(r"goal|afford|target|can i buy", q):
        return "goal_status"
    trend = re.search(r"trend|increas|decreas|chang|pattern|going|saving (more|less)|went (up|down)", q)
    if re.search(r"saving|saved", q):
        return "savings_trend" if trend else "savings"
    if re.search(r"income|earn|salary|money received", q):
        return "income"
    if re.search(r"highest|largest|most|top", q) and re.search(r"spen|expense|category", q):
        return "top_category"
    if trend and re.search(r"spen|expense|expenditure", q):
        return "spending_trend"
    if re.search(r"spen[dt]|expense|expenditure|cost|how much", q):
        return "category_total" if category else "expenses"
    return "unknown"


def money(amount):
    return f"₹{amount:,.2f}".removesuffix(".00")


def response(intent, answer, data=None):
    return {"intent": intent, "answer": answer, "data_used": data or {}}


def handle_question(question, df, goals, previous_question=None, today=None):
    q = question.strip()
    if previous_question and re.fullmatch(
        rf"(?:and |what about )?(?:in )?{MONTH_EXPRESSION.pattern}[?!. ]*", q, re.I
    ):
        q = MONTH_EXPRESSION.sub("", previous_question) + " " + q
    category = category_for(q, df)
    intent = classify_intent(q, category)
    matching_goals = [g for g in goals if mentions(q, g["name"])]
    if intent == "unknown" and any(q.strip(" ?").casefold() == g["name"].casefold() for g in matching_goals):
        intent = "goal_status"
    if intent == "goal_status":
        choices = matching_goals or goals
        if not choices:
            return response(intent, "Create a savings goal first so I can check your progress.")
        if len(choices) > 1:
            return response(intent, "Which goal do you mean? " + ", ".join(g["name"] for g in choices))
        g = choices[0]
        return response(intent, f"{g['name']}: {g['feasibility_note']}", g)
    if intent == "unknown":
        return response(intent, "Try asking about spending, income, savings, goals or a percentage change in a category.")
    if df.empty:
        return response(intent, "Add or import transactions first so I can calculate that.")

    if intent == "simulate":
        percent = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", q, re.I)
        direction = re.search(r"reduce|cut|less|lower|decrease", q, re.I)
        increasing = re.search(r"increase|more|raise", q, re.I)
        if not category or not percent or bool(direction) == bool(increasing):
            return response(intent, "Give a category, direction and percentage, such as ‘reduce Shopping by 20%’.")
        change = float(percent[1]) / 100 * (-1 if direction else 1)
        if change < -1:
            return response(intent, "Choose a spending reduction of 100% or less.")
        result = simulation.run_forward_simulation(df, {"category_pct_changes": {category: change}}, horizon_months=6)
        delta = result["delta"]["additional_monthly_savings"]
        return response(intent, f"Changing {category} spending by {change:+.0%} would change monthly savings by {money(delta)}.", result)

    if intent == "spending_trend":
        finding = analytics.period_over_period_change(df, category=category)
        if not finding["available"]:
            return response(intent, "There are no matching expenses to compare.")
        answer = (f"Spending was {money(finding['recent_period_total'])} in the latest 30-day "
                  f"window versus {money(finding['prior_period_total'])} in the preceding 30 days.")
        if not category:
            expenses = df[df["transaction_type"] == "expense"]
            end = expenses["date"].max()
            cutoff = end - pd.Timedelta(days=30)
            recent = expenses[expenses["date"] > cutoff].groupby("category")["amount"].sum()
            prior = expenses[(expenses["date"] <= cutoff) & (expenses["date"] > end - pd.Timedelta(days=60))]
            changes = recent.subtract(prior.groupby("category")["amount"].sum(), fill_value=0)
            if not changes.empty and changes.max() > 0:
                answer += f" The largest category increase was {changes.idxmax()} (+{money(changes.max())})."
        return response(intent, answer, finding)
    if intent == "savings_trend":
        months = analytics.monthly_trend(df)
        if len(months) < 2:
            return response(intent, "I need two months of transactions to compare savings.")
        a, b = months[-2:]
        return response(intent, f"Net savings went from {money(a['net'])} in {a['month']} to {money(b['net'])} in {b['month']}.", {"monthly_trend": months})

    period = MONTH_EXPRESSION.search(q)
    if period:
        current = pd.Period(today or date.today(), freq="M")
        if period["relative"]:
            month = current - int(period["relative"].lower() == "last")
        else:
            year = int(period["year"]) if period["year"] else current.year
            month = pd.Period(year=year, month=MONTH_NUMBERS[period["name"].lower()], freq="M")
        df = df[df["date"].dt.to_period("M") == month]
        label = str(month)
    else:
        end = df["date"].max()
        df = df[df["date"] >= end - pd.Timedelta(days=90)]
        label = f"{(end - pd.Timedelta(days=90)).date()} to {end.date()}"
    if intent == "expenses" and not category and re.search(r"\b(?:on|for|at)\s+\w+", MONTH_EXPRESSION.sub("", q), re.I):
        return response(intent, "Which spending category do you mean? Try the category name shown in Transactions.")
    if intent == "top_category":
        top = analytics.top_categories(df)
        answer = f"{top[0]['category']} led at {money(top[0]['total'])}" if top else "No expenses recorded"
        return response(intent, f"{answer} ({label}).", {"top_categories": top})
    if intent == "category_total":
        rows = df[df["category"].fillna("").astype(str).str.casefold() == category.casefold()]
        total = analytics.summarize(rows)["total_expenses"]
        return response(intent, f"You spent {money(total)} on {category} ({label}).", {"category": category, "total": total, "period": label})
    summary = analytics.summarize(df)
    key, title = {"income": ("total_income", "Income"), "expenses": ("total_expenses", "Spending"), "savings": ("net_savings", "Net savings")}[intent]
    return response(intent, f"{title} was {money(summary[key])} ({label}).", summary)
