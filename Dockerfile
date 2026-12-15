FROM python:3.11-slim

WORKDIR /app

# No compiler: every dependency here ships a cp311 wheel, and the CI log
# shows zero source builds -- gcc was 84 MB of the image for nothing.
# libstdc++6, which numpy and pandas link against, is already in the base
# image (python:3.11-slim ships 14.2.0-19).

# Copy local dependency packages (context = trading root)
COPY data-access-lib /deps/data-access-lib
COPY quant-strategies /deps/quant-strategies
COPY strategy-cores /deps/strategy-cores

# Install local packages. strategy-cores backs the core-driven strategies
# (daily_sma_cross); without it quant-strategies leaves those keys out of
# STRATEGY_MAP and every task for them fails with "Unknown strategy".
RUN pip install --no-cache-dir -e /deps/data-access-lib \
    && pip install --no-cache-dir -e /deps/quant-strategies \
    && pip install --no-cache-dir -e /deps/strategy-cores

# Copy requirements and install
COPY backtest-worker/requirements.txt .
RUN grep -v '^-e ' requirements.txt > /tmp/requirements_filtered.txt \
    && pip install --no-cache-dir -r /tmp/requirements_filtered.txt

COPY backtest-worker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Copy application code
COPY backtest-worker/ /app

WORKDIR /app/worker

ENTRYPOINT ["/entrypoint.sh"]
