FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    INVOICE_OLLAMA_HOST=http://host.docker.internal:11434

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir -e .

COPY app/ ./app/
COPY .streamlit/ ./.streamlit/
COPY data/ ./data/
COPY evals/ ./evals/

EXPOSE 8501
CMD ["streamlit", "run", "app/ui.py", "--server.address=0.0.0.0", "--server.headless=true", "--browser.gatherUsageStats=false"]
