# Weather App: Application and CI

A Flask app that shows a 7-day forecast for any city, with a Jenkins pipeline that tests, scans, builds and signs its image. It is the application part of a GitOps platform on Amazon EKS.

| Repo | Contents |
|---|---|
| [**weather-app**](https://github.com/TomerBahar22/weather-app) (this one) | the app, its Dockerfile and the Jenkins pipeline |
| [**weather-gitops**](https://github.com/TomerBahar22/weather-gitops) | Helm chart and Argo CD applications |
| [**Terraform_weather-app**](https://github.com/TomerBahar22/Terraform_weather-app) | AWS infrastructure |

## Architecture

```mermaid
flowchart LR
    push[Merge to main] --> checks["Gitleaks, Pylint, Pytest,<br/>Semgrep, Trivy"]
    checks --> build["Build (rootless BuildKit)"]
    build --> ecr[(Amazon ECR)]
    ecr --> sign["Sign with Cosign<br/>(AWS KMS key)"]
    promote["Merge to stage<br/>or production"] --> verify["Check image<br/>and signature"]
    verify --> gitops["Update the tag<br/>in the GitOps repo"]
    gitops --> argo[Argo CD deploys]
```

At runtime the app calls WeatherAPI and uses Redis, MongoDB and PostgreSQL. Each one is optional: leave its variable empty and the feature is off.

## Stack and design decisions

Python, Flask, Gunicorn, Redis, MongoDB, PostgreSQL, OpenTelemetry, Prometheus client, Docker, Jenkins, Cosign, Trivy, Semgrep, Gitleaks.

| Decision | Why |
|---|---|
| Build once on `main`, then promote the same image | Stage and production run exactly what was tested |
| Tags come from `VERSION`, and ECR tags are immutable | A release can't be overwritten |
| Images are signed by digest with a KMS key | The private key never leaves KMS, and unsigned images aren't promoted |
| Jenkins updates Git and doesn't deploy | Argo CD does the deployment, so CI needs no access to the app namespaces |
| Agents are pods with EKS Pod Identity | No static AWS keys |
| Redis caches API responses; cache and history errors are only logged | An outage there doesn't break the forecast |
| WeatherAPI calls are traced by hand | Automatic tracing would record the URL, which contains the API key |

## Run locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export API_WEATHER=<WeatherAPI key>
gunicorn --bind 127.0.0.1:8080 app:app
```

Open http://localhost:8080. Stop it with `Ctrl+C`.

Run the tests with `pip install pytest && python -m pytest -q tests`.

| Variable | Purpose |
|---|---|
| `API_WEATHER` | WeatherAPI key (required) |
| `REDIS_URL` | response cache |
| `MONGO_URI` | search history |
| `DATABASE_URL` and `SECRET_KEY` | user accounts |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | traces |
| `METRICS_PORT` | Prometheus metrics, default `9200` |

## Release

| Branch | Pipeline |
|---|---|
| `main` | all checks, build, push, sign |
| `stage` | verify the image and signature, update the stage tag; Argo CD syncs automatically |
| `production` | the same for production; the sync in Argo CD is manual |

## Status

**Done:** the forecast, city autocomplete, caching, search history, user accounts, metrics and traces, and the full pipeline above. The latest version is `v1.7.5`.

**Planned:** more tests. Today they are smoke tests of the main routes and don't cover the databases.

> This is a public copy of a private working repo, so it starts with a single commit. Account IDs, certificate IDs and IP addresses are placeholders.
