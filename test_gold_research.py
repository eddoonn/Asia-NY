import pandas as pd
import pytest
from gold_study import evaluate, metrics, select_candidate, paired_interval
from test_gold_execution import START, FLAT
from gold import Session


def test_comparable_session_and_cost_accounting():
    import numpy as np
    asset = Session(START, FLAT, pd.date_range(START, periods=2, freq="5min"),
                    np.array([[95, 105, 94, 104], [104, 107, 99, 99]]),
                    100., 90., np.array([4., 4.]), 1., 5)
    table = evaluate([asset])
    assert len(table) == 6
    roll = table.loc[table.model=="rolling"]
    assert metrics(roll)["net_r"] == pytest.approx(.675)
    assert metrics(roll, cost=.6)["net_r"] == pytest.approx(.60)
    assert metrics(table.loc[table.model=="rolling-trend"])["trades"] == 0


def test_selection_cannot_use_holdout_and_filters_losing_candidate():
    table = pd.DataFrame([dict(date=pd.Timestamp(f"{y}-01-03"), model=name,
                               r=value) for y in [2015, 2018, 2023]
                          for name, value in [("rolling", -.1), ("rolling-trend", -0.05),
                                              ("fixed", 0.), ("fixed-trend", .1 if y<2021 else -100)]])
    assert select_candidate(table) == "fixed-trend"
    table.loc[table.date.dt.year==2015, "r"] = -1
    assert select_candidate(table) is None
    low, high = paired_interval(table[table.date.dt.year==2018], "fixed-trend", "fixed")
    assert low == pytest.approx(.1) and high == pytest.approx(.1)
