FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-ui.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-ui.txt
COPY orchestrator ./orchestrator
COPY ui ./ui
ENV DATA_DIR=/data
RUN mkdir -p /data && chown nobody /data
USER nobody
EXPOSE 8100 8501
CMD ["uvicorn", "--factory", "orchestrator.api:create_app", "--host", "0.0.0.0", "--port", "8100"]
