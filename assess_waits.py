"""Score frozen forecasts against independently observed border waits."""
import sys
import pandas as pd
import numpy as np


def report(path):
    df = pd.read_csv(path)
    keys = ["model_version", "airport", "terminal", "queue"]
    if df.empty or df[keys].isna().any().any():
        raise ValueError("Supply observations with complete group fields")
    for col in ["observed_min", "forecast_min"]:
        values = pd.to_numeric(df[col], errors="raise")
        if (values < 0).any() or np.isinf(values).any():
            raise ValueError("Expected nonnegative finite minutes")
        df[col] = values
    if df.observed_min.isna().any():
        raise ValueError("Missing observed waits")
    df["error"] = df.forecast_min - df.observed_min
    df["absolute"] = df.error.abs()
    return df.groupby(keys).agg(observations=("error", "size"), forecasts=("error", "count"),
                                MAE_min=("absolute", "mean"), bias_min=("error", "mean"),
                                p90_absolute_min=("absolute", lambda s: s.quantile(.9))).round(2)


if __name__ == "__main__":
    print(report(sys.argv[1]).to_string())
