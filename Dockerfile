FROM python:3.14.10-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y pip
COPY . .
RUN useradd --uid 10001 --create-home weatheruser
USER 10001
EXPOSE 8080 9200
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "app:app"]
