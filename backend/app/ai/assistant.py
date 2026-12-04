"""Route chat questions to SpendWise calculations using the signed-in user's data."""
import re
from datetime import date, timedelta
import math

import pandas as pd

from app.ai.periods import TOKEN, Window, split_periods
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
    "restaurant": "Dining", "restaurants": "Dining", "eating out": "Dining",
    "rent": "Housing", "medical": "Health",
}


def mentions(question, name):
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", question, re.I) is not None


def money(amount):
    return f"₹{amount:,.2f}".removesuffix(".00")


def response(intent, answer, data=None):
    return {"intent": intent, "answer": answer, "data_used": data or {}}


def simulate(text, df, filters, windows):
    example = "Try ‘What if I reduce Shopping by 20%?’ or add a historical month to replay."
    if set(filters) != {"category"} or len(windows) > 1:
        return response("clarify", example)
    pattern = (
        r"(?:what if i|if i|simulate) (?P<verb>reduce|cut|increase|raise|lower|decrease|spend)"
        r"(?: (?:my|spending|spend|on|by))* (?P<pct>\d+(?:\.\d+)?)\s*(?:%|percent)"
        r"(?: (?P<direction>less|more))?(?: (?:in|on|during|for))*"
    )
    match = re.fullmatch(pattern, " ".join(text.split()))
    if not match or (match["verb"] == "spend") != bool(match["direction"]):
        return response("clarify", example)
    reducing = match["verb"] in {"reduce", "cut", "lower", "decrease"} or match["direction"] == "less"
    change = float(match["pct"]) / 100 * (-1 if reducing else 1)
    if not math.isfinite(change) or abs(change) > 1e10 or change < -1:
        return response("clarify", "Choose a valid percentage. A reduction can be at most 100%.")
    category = filters["category"]
    assumptions = {"category_pct_changes": {category: change}}
    if windows:
        period = windows[0]
        if period.select(df).empty:
            return response("clarify", f"No recorded transactions for {period.label}.")
        start = max(period.start, df.date.min().date())
        end = min(period.end, df.date.max().date())
        result = simulation.run_time_machine_simulation(df, assumptions, start, end)
        delta = result["delta"]["additional_savings_over_period"]
        basis = f"recorded period {period.label}"
    else:
        result = simulation.run_forward_simulation(df, assumptions, horizon_months=6)
        delta = result["delta"]["additional_monthly_savings"]
        basis = "per month at the recent spending pace"
    return response("simulate", f"Changing {category} by {change:+.2%} "
                    f"would change savings by {money(delta)} ({basis}).", result)


def recent_trend(intent, df, category):
    if intent == "spending_trend":
        finding = analytics.period_over_period_change(df, category=category)
        if not finding["available"]:
            return response(intent, "There are no matching expenses to compare.")
        answer = (f"Spending was {money(finding['recent_period_total'])} in the latest 30-day "
                  f"window versus {money(finding['prior_period_total'])} in the preceding 30 days.")
        if not category and finding["recent_period_total"] > finding["prior_period_total"]:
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


# Accept known words only after extracting filters. An unknown qualifier (e.g.
# "excluding rent" or "over 500") must never fall through to a ledger total.
FILLER = set("""i me my we our the a an how what which where much many did do does have had has
was were is are of on for in at by from to between during through until and all overall total altogether
show tell please give get amount money category categories merchant merchants payment method
via using paid pay spent spend spending expenses expense expenditure cost costs purchases purchase
transaction transactions payments income earn make made earned earnings salary received savings saving save saved
net rate average mean count number highest largest biggest maximum lowest smallest minimum most least top
compare versus vs compared with more less than about went towards go goes per each single
trend change changed increase increased decrease decreased why pattern going""".split())
GUIDE = ("I couldn’t reliably match the whole question. Try ‘Dining spend in September’, "
         "‘largest expense last month’, or ‘compare savings in July vs August’.")


def filters_for(text, df):
    # Match full stored names before aliases so, for example, a rent merchant
    # is consumed as one name rather than as both a merchant and a category.
    choices = []
    for field in ("merchant", "category", "payment_method"):
        if field in df:
            choices.extend((str(v), field, v) for v in df[field].dropna().unique() if str(v).strip())
    choices.extend((alias, "category", value) for alias, value in ALIASES.items())
    chosen = {}
    for name, field, value in sorted(choices, key=lambda item: -len(item[0])):
        # Income is a metric as well as a possible category.
        if field == "category" and name.lower() == "income":
            continue
        pattern = rf"(?<!\w){re.escape(name)}(?!\w)"
        text, count = re.subn(pattern, " ", text, flags=re.I)
        if count:
            if field in chosen and str(chosen[field]).casefold() != str(value).casefold():
                raise ValueError("Please ask about one category, merchant or payment method at a time.")
            chosen[field] = value
    return text, chosen


def calculate(rows, metric, grouping):
    if metric in ("income", "savings", "savings_rate"):
        summary = analytics.summarize(rows)
        key = {"income": "total_income", "savings": "net_savings", "savings_rate": "savings_rate"}[metric]
        if metric == "savings_rate" and not summary["total_income"]:
            return None, ""
        return summary[key], ""
    if metric not in ("transaction_count", "average_transaction", "highest_transaction", "lowest_transaction"):
        rows = rows[rows["transaction_type"] == "expense"]
    if metric in ("count", "transaction_count"):
        return len(rows), ""
    if metric in ("average", "average_transaction"):
        return (float(rows.amount.mean()) if len(rows) else None), ""
    if metric in ("highest", "lowest", "highest_transaction", "lowest_transaction"):
        if rows.empty:
            return None, ""
        if grouping:
            totals = rows.groupby(grouping)["amount"].sum()
            if totals.empty:
                return None, ""
            key = totals.idxmax() if metric == "highest" else totals.idxmin()
            return float(totals[key]), str(key)
        record = rows.loc[rows.amount.idxmax() if metric.startswith("highest") else rows.amount.idxmin()]
        return float(record.amount), f"{record.date.date()} · {record.get('merchant') or record.category}"
    return float(rows.amount.sum()), ""


def default_window(df):
    end = df["date"].max().date()
    start = end - timedelta(days=90)
    return Window(start, end, f"{start} to {end}")


def compare_categories(text, windows, df, q):
    comparison = re.fullmatch(
        r"\s*(?:compare\s+)?([\w -]+?)\s+(?:vs\.?|versus|compared (?:to|with)|and)\s+"
        r"([\w -]+?)(?:\s+(?:spend|spending|expenses))?(?:\s+(?:in|during|for))?\s*", text
    )
    if comparison and len(windows) <= 1 and (
            "compare" in text or re.search(r"\b(?:vs|versus)\b", text)):
        subjects = []
        for side in comparison.groups():
            extra, chosen = filters_for(side.strip(), df)
            if extra.strip() or set(chosen) != {"category"}:
                break
            subjects.append(chosen["category"])
        if len(subjects) == 2:
            period = windows[0] if windows else default_window(df)
            totals = {name: analytics.summarize(period.select(df[df.category == name]))["total_expenses"]
                      for name in subjects}
            amounts = "; ".join(f"{name}: {money(total)}" for name, total in totals.items())
            return response("compare_categories", f"{period.label} — {amounts}.",
                            {"totals": totals, "period": period.label, "resolved_question": q[:1000]})
    return None


def handle_question(question, df, goals, previous_question=None, today=None):
    today = today or date.today()
    q = question.strip().lower().rstrip("?!.").strip()
    # Reuse the prior topic for a date-only follow-up. The browser retains
    # the complete resolved question so consecutive follow-ups work too.
    remainder = TOKEN.sub("", q)
    if previous_question and TOKEN.search(q) and re.fullmatch(
            r"(?:\s|\.|,|\b(?:and|what|how|about|in|for|during)\b)*", remainder):
        try:
            old_text, old_windows = split_periods(previous_question.lower(), today)
        except (ValueError, OverflowError):
            return response("clarify", GUIDE)
        if len(old_windows) > 1:
            return response("clarify", "Please repeat the measure and both comparison periods.")
        q = old_text.strip(" ?!.") + " " + TOKEN.search(q)[0]
    elif previous_question and re.match(r"^(?:and|what about|how about) ", q):
        try:
            topic = re.sub(r"^(?:and|what about|how about) ", "", q)
            remaining, new_filters = filters_for(topic, df)
            if not remaining.strip() and len(new_filters) == 1:
                old_text, old_filters = filters_for(previous_question.lower(), df)
                if set(old_filters) == set(new_filters):
                    q = old_text + " " + topic
        except ValueError:
            return response("clarify", GUIDE)
    named_goals = [g for g in goals if mentions(q, g["name"])]
    exact_goal = any(q == g["name"].casefold() for g in named_goals)
    if exact_goal or re.search(r"\b(goal|goals|afford|target)\b", q):
        if not goals:
            return response("goal_status", "Create a savings goal first so I can check your progress.")
        if len(named_goals) == 1:
            name = named_goals[0]["name"].casefold()
            frame = q.replace(name, "").strip()
            if frame not in ("", "goal", "can i afford", "can i afford my", "can i afford my goal",
                             "am i on track for", "am i on track for my", "goal status for"):
                return response("clarify", "Ask for a saved goal by name to check its feasibility.")
            goal = named_goals[0]
        elif q in ("can i afford my goal", "goal status", "my goal", "am i on track for my goal") and len(goals) == 1:
            goal = goals[0]
        else:
            return response("goal_status", "Choose a saved goal by name: " + ", ".join(g["name"] for g in goals))
        return response("goal_status", f"{goal['name']}: {goal['feasibility_note']}", goal)
    if df.empty:
        return response("unknown", "Add or import transactions first so I can calculate that.")
    try:
        text, windows = split_periods(q, today)
        compared = compare_categories(text, windows, df, q)
        if compared:
            return compared
        text, filters = filters_for(text, df)
    except (ValueError, OverflowError) as exc:
        return response("clarify", f"Please check the dates or filters. {exc}")
    if re.search(r"\b(what if|simulate|scenario)\b|\bif i (reduce|cut|save|spend)", q):
        return simulate(text, df, filters, windows)
    if re.search(r"\b(?:forecast|predict|anomal(?:y|ies)|recurring|subscriptions)\b", text):
        return response("clarify", "Open Dashboard for forecasts, unusual transactions and recurring charges.")
    words = set(re.findall(r"[\w]+|[^\w\s?.,!]", text))
    if "rate" in words and words & {"change", "trend", "increase", "decrease"} and not windows:
        return response("clarify", "Choose two periods to compare savings rates.")
    if words - FILLER:
        return response("clarify", GUIDE)
    income = bool(words & {"income","earn","earned","earnings","salary","received","make","made"})
    savings = bool(words & {"savings","saving","saved","save"})
    expense = bool(words & {"spend","spent","spending","cost","costs","expenses","expense","purchases","purchase","pay","paid","expenditure"})
    if sum((income, savings, expense)) > 1 or (savings and filters):
        return response("clarify", "Please ask for one measure: income, expenses or overall net savings.")
    if not (income or savings or expense or filters or words & {"transaction","transactions","payments"}):
        return response("clarify", GUIDE)
    trend = bool(words & {"trend","increase","increased","decrease","decreased","change","changed","pattern"})
    if ("where" in words or "which" in words) and not words & {"highest","largest","biggest","most","top","lowest","smallest","least"}:
        return response("clarify", "Try ‘Which category had the highest spending?’ or name a merchant.")
    if "all" in words and not windows:
        windows = [Window(date.min, date.max, "all recorded dates")]
    if trend and not windows:
        if income or set(filters)-{"category"} or (savings and filters):
            return response("clarify", "Choose two months to compare, such as ‘income in July vs August’.")
        return recent_trend("savings_trend" if savings else "spending_trend", df, filters.get("category"))
    if trend and len(windows) == 1 and re.fullmatch(r"\d{4}-\d{2}", windows[0].label):
        prior = pd.Period(windows[0].label, freq="M") - 1
        windows.insert(0, Window(prior.start_time.date(), prior.end_time.date(), str(prior)))
    if len(windows) == 2 and any(w.select(df).empty for w in windows):
        return response("clarify", "There are no recorded transactions in one or both requested periods, so I can’t compare them.")
    if (trend or "compare" in words or "than" in words) and len(windows) != 2:
        return response("clarify", "Choose two periods to compare, such as ‘Dining spend in July vs August’.")
    count = "how many" in q or bool(words & {"count","number"})
    average = bool(words & {"average","mean"})
    high = bool(words & {"largest","highest","biggest","maximum","most","top"})
    low = bool(words & {"smallest","lowest","minimum","least"})
    if sum((count, average, high, low)) > 1 or ((income or savings) and any((count, average, high, low))):
        return response("clarify", GUIDE)
    if words & {"transaction", "transactions"} and not any((count, high, low, average, expense, income, savings)):
        return response("clarify", "Ask for a transaction count, an average, or the largest transaction.")
    grouping = None
    if words & {"category","categories"}:
        grouping = "category"
    elif words & {"merchant","merchants"}:
        grouping = "merchant"
    if (high or low) and not grouping and not words & {"transaction","transactions","purchase","purchases","expense","payment","single"}:
        grouping = "category"
    if grouping and not (high or low) and not filters:
        return response("clarify", "Ask for the highest spending category or name one category to total.")
    if re.search(r"\b(?:by category|by merchant|breakdown|list|each category)\b", text) and not (high or low):
        return response("clarify", "Open Dashboard for a full breakdown, or ask for the highest spending category.")
    if (words & {"more","less"}) and len(windows) != 2 and not trend:
        return response("clarify", GUIDE)
    if (words & {"each","per"}) and not average:
        return response("clarify", GUIDE)
    if (words & {"average","mean"}) and (words & {"each","per"}):
        return response("clarify", "I can calculate the average expense transaction for a period.")
    if "rate" in words and not savings:
        return response("clarify", GUIDE)
    if count:
        metric = "count" if expense else "transaction_count"
    elif high or low:
        metric = "highest" if high else "lowest"
        if not grouping and not expense and words & {"transaction", "transactions"}:
            metric += "_transaction"
    elif average:
        metric = "average_transaction" if not expense and words & {"transaction", "transactions"} else "average"
    else:
        metric = "savings" if savings else "income" if income else "expenses"
        if savings and "rate" in words:
            metric = "savings_rate"
    if not windows:
        windows = [default_window(df)]
    rows = df
    for field, value in filters.items():
        rows = rows[rows[field].fillna("").astype(str).str.casefold() == str(value).casefold()]
    title = {"expenses":"Spending", "income":"Income", "savings":"Net savings", "savings_rate":"Savings rate", "count":"Expense count",
             "transaction_count":"Transaction count", "average_transaction":"Average transaction", "average":"Average expense",
             "highest":"Highest", "lowest":"Lowest", "highest_transaction":"Largest transaction", "lowest_transaction":"Smallest transaction"}[metric]
    if grouping and (high or low):
        title += " spending " + grouping
    elif metric in ("highest", "lowest"):
        title += " expense"
    if filters:
        title += " (" + ", ".join(str(v) for v in filters.values()) + ")"
    results, answers = [], []
    for w in windows:
        value, detail = calculate(w.select(rows), metric, grouping)
        amount = "no matching records" if value is None else str(value) if count else money(value)
        if metric == "savings_rate":
            amount = "no recorded income" if value is None else f"{value:.2f}%"
        answers.append(f"{w.label}: {amount}" + (f" · {detail}" if detail else ""))
        results.append({"period":w.label, "value":value, "detail":detail})
    if len(results) == 2 and all(r["value"] is not None for r in results):
        diff = results[1]["value"] - results[0]["value"]
        difference = str(diff) if count else money(diff)
        if metric == "savings_rate":
            difference = f"{diff:.2f} percentage points"
        answers.append("Second minus first: " + difference)
    intent = "category_total" if metric == "expenses" and "category" in filters else metric
    data = {"results": results, "filters": filters, "resolved_question": q[:1000]}
    if len(windows) == 1 and metric in ("expenses", "income", "savings"):
        data.update(analytics.summarize(windows[0].select(rows)))
        if intent == "category_total":
            data.update(category=filters["category"], total=results[0]["value"], period=windows[0].label)
    if grouping == "category" and metric == "highest" and len(windows) == 1:
        intent = "top_category"
        data["top_categories"] = analytics.top_categories(windows[0].select(rows))
    return response(intent, title + " — " + "; ".join(answers) + ".", data)
