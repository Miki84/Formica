# Formica: Datenschutz-Prüfung (Presidio Analyzer mit deutschem spaCy-Modell)
FROM python:3.12-slim
ARG SPACY_MODEL=de_core_news_md
RUN pip install --no-cache-dir "presidio-analyzer>=2.2,<3" \
    && python -m spacy download ${SPACY_MODEL} \
    && pip cache purge || true
COPY server.py /app/server.py
WORKDIR /app
ENV PYTHONUNBUFFERED=1 GUARD_PORT=8000 GUARD_SPACY=${SPACY_MODEL}
USER 65534:65534
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
CMD ["python", "/app/server.py"]
