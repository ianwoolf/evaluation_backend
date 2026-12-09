ARG WORKER_IMAGE=evaluation-worker:refund-eval-20261208
FROM ${WORKER_IMAGE}
USER root
COPY pyproject.toml README.md /app/
COPY src/ /app/src/
RUN pip install --no-cache-dir '.[refund]'
ENV PYTHONPATH=/app/src
USER worker
ENTRYPOINT ["python", "-m", "uvicorn", "evaluation_backend.refund.service:app", "--host", "0.0.0.0", "--port", "8003"]
