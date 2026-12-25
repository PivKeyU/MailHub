FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY mailhub ./mailhub
RUN pip install --no-cache-dir . \
 && useradd --uid 1000 app \
 && install -d -o app -g app -m 700 /data
USER app
ENV MAILHUB_DATA=/data MAILHUB_HOST=0.0.0.0 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765
HEALTHCHECK CMD python -c "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8765/health', timeout=3)"
ENTRYPOINT ["mailhub"]
CMD ["serve"]
