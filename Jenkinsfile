def podYaml = '''
apiVersion: v1
kind: Pod
metadata:
  labels:
    jenkins: agent
spec:
  serviceAccountName: jenkins-agent
  containers:
    - name: jnlp
      image: jenkins/inbound-agent:3391.va_37fa_a_305d6d-3-jdk21
      resources:
        requests:
          cpu: "200m"
          memory: "256Mi"
    - name: python
      image: python:3.14-slim
      command: ["sleep"]
      args: ["infinity"]
    - name: aws
      image: amazon/aws-cli:2.37.4
      command: ["sleep"]
      args: ["infinity"]
    - name: buildkit
      image: moby/buildkit:v0.33.0-rootless
      securityContext:
        runAsUser: 1000
        runAsGroup: 1000
        seccompProfile:
          type: Unconfined
      command: ["sleep"]
      args: ["infinity"]
      env:
        - name: BUILDKITD_FLAGS
          value: --oci-worker-no-process-sandbox
    - name: gitleaks
      image: zricethezav/gitleaks:v8.28.0
      command: ["sleep"]
      args: ["infinity"]
    - name: trivy
      image: aquasec/trivy:0.67.2
      command: ["sleep"]
      args: ["infinity"]
    - name: semgrep
      image: semgrep/semgrep:1.140.0
      command: ["sleep"]
      args: ["infinity"]
      resources:
        requests:
          memory: "512Mi"
'''

pipeline {
  agent {
    kubernetes {
      defaultContainer 'buildkit'
      yaml podYaml
    }
  }

  options {
    timeout(time: 30, unit: 'MINUTES')
    buildDiscarder(logRotator(numToKeepStr: '20'))
    disableConcurrentBuilds()
  }

  environment {
    ECR_REGISTRY    = "123456789012.dkr.ecr.eu-north-1.amazonaws.com"
    ECR_REPO        = "weather-app"
    AWS_REGION      = "eu-north-1"
    CD_REPO         = "10.0.17.18/tomer.bahar/gitops.git"
    COSIGN_VERSION  = "v2.4.1"   // installed into the aws container at runtime (the cosign image has no shell)
    COSIGN_SHA256   = "8b24b946dd5809c6bd93de08033bcf6bc0ed7d336b7785787c080f574b89249b"   // cosign-linux-amd64 of COSIGN_VERSION
    COSIGN_KEY      = "awskms:///alias/weather-app-cosign"   // the private key never leaves KMS
  }

  // check the VERSION using the VERSION file
  stages {
    stage('Resolve version') {
      steps {
        script {
          env.IMAGE_TAG = readFile('VERSION').trim()
          if (!env.IMAGE_TAG) { error("VERSION file is empty") }
          echo "Branch ${env.BRANCH_NAME} -> ${ECR_REPO}:${env.IMAGE_TAG}"
        }
      }
    }

    // secrets committed anywhere in the git history (every branch and MR)
    stage('Gitleaks') {
      steps {
        container('gitleaks') {
          sh '''
            set -eu
            git config --global --add safe.directory "$WORKSPACE" # allow gitleaks to run with agent user
            gitleaks git --redact --verbose --exit-code 1 .
          '''
        }
      }
    }

    // static analysis of the Python/Flask code: on MRs into main (blocks the merge) and on main
    stage('Lint') {
      when { anyOf { branch 'main'; changeRequest target: 'main' } }
      steps {
        container('python') {
          sh """
            set -eu
            pip install --quiet pylint
            pylint --fail-under=5.0 --recursive=y .
          """
        }
      }
    }

    // unit tests of the Python/Flask code: on MRs into main (blocks the merge) and on main
    stage('Test') {
      when { anyOf { branch 'main'; changeRequest target: 'main' } }
      steps {
        container('python') {
          sh """
            set -eu
            pip install --quiet -r requirements.txt pytest==9.1.1
            python -m pytest -q tests
          """
        }
      }
    }

    // static analysis of the Python/Flask code: on MRs into main (blocks the merge) and on main
    stage('Semgrep') {
      when { anyOf { branch 'main'; changeRequest target: 'main' } }
      steps {
        container('semgrep') {
          sh 'semgrep scan --config p/python --config p/flask --config p/secrets --error --metrics=off .'
        }
      }
    }

    // CRITICAL CVEs in the Python libraries (requirements.txt); only ones that have a fix
    stage('Trivy dependencies') {
      when { anyOf { branch 'main'; changeRequest target: 'main' } }
      steps {
        container('trivy') {
          sh 'trivy fs --scanners vuln --severity CRITICAL --ignore-unfixed --exit-code 1 .'
        }
      }
    }


    // CRITICAL CVEs in the base image (FROM in Dockerfile) and in the Dockerfile itself
    stage('Trivy Dockerfile') {
      when { anyOf { branch 'main'; changeRequest target: 'main' } }
      steps {
        container('trivy') {
          sh '''
            set -eu
            trivy config --severity HIGH,CRITICAL --exit-code 1 Dockerfile
            BASE=$(awk 'toupper($1)=="FROM" {print $2; exit}' Dockerfile)
            echo "Scanning base image $BASE"
            trivy image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 "$BASE"
          '''
        }
      }
    }

    // build and push the image to ECR (only on main)
    stage('Build & Push') {
      when { branch 'main' }
      steps {
        container('aws') {
          sh '''
            set -eu
            aws ecr get-login-password --region "$AWS_REGION" > "$WORKSPACE/ecr-token"
          '''
        }
        container('buildkit') {
          sh """
            set -eu
            IMAGE="${ECR_REGISTRY}/${ECR_REPO}:${IMAGE_TAG}"
            echo "Pushing \$IMAGE"
            mkdir -p ~/.docker
            AUTH=\$(printf "AWS:%s" "\$(cat \$WORKSPACE/ecr-token)" | base64 | tr -d '\\n')
            printf '{"auths":{"%s":{"auth":"%s"}}}' "${ECR_REGISTRY}" "\$AUTH" > ~/.docker/config.json
            buildctl-daemonless.sh build \\
              --frontend dockerfile.v0 \\
              --local context=. \\
              --local dockerfile=. \\
              --output type=image,name="\$IMAGE",push=true \\
              --metadata-file "\$WORKSPACE/build-meta.json"
            rm -f "\$WORKSPACE/ecr-token"
          """
        }
      }
    }

    // sign the pushed image BY DIGEST
    stage('Sign image') {
      when { branch 'main' }
      steps {
        container('aws') {
          sh '''
            set -eu
            curl -sSfL -o /tmp/cosign \
              "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64"
            echo "${COSIGN_SHA256}  /tmp/cosign" | sha256sum -c -   # stop if the binary isn't the expected one
            chmod +x /tmp/cosign
            DIGEST=$(grep -o '"containerimage.digest": *"[^"]*"' "$WORKSPACE/build-meta.json" | cut -d'"' -f4)
            [ -n "$DIGEST" ] || { echo "no image digest in build-meta.json"; exit 1; }
            aws ecr get-login-password --region "$AWS_REGION" \
              | /tmp/cosign login --username AWS --password-stdin "$ECR_REGISTRY"
            # KMS signs the digest; --tlog-upload=false keeps it out of the public Rekor log
            /tmp/cosign sign --yes --key "$COSIGN_KEY" --tlog-upload=false \
              "$ECR_REGISTRY/$ECR_REPO@$DIGEST"
            echo "signed $ECR_REPO:$IMAGE_TAG ($DIGEST)"
          '''
        }
      }
    }

    // verify that the image exists in ECR (only on stage/prod)
    stage('Verify image exists') {
      when { anyOf { branch 'stage'; branch 'production' } }
      steps {
        container('aws') {
          sh '''
            set -eu
            aws ecr describe-images --region "$AWS_REGION" \
              --repository-name "$ECR_REPO" --image-ids imageTag="$IMAGE_TAG" >/dev/null \
            || { echo "Image $ECR_REPO:$IMAGE_TAG not in ECR - merge to main first"; exit 1; }
          '''
        }
      }
    }

    // only images signed by this pipeline may be promoted to stage / prod
    stage('Verify signature') {
      when { anyOf { branch 'stage'; branch 'production' } }
      steps {
        container('aws') {
          sh '''
            set -eu
            curl -sSfL -o /tmp/cosign "https://github.com/sigstore/cosign/releases/download/$COSIGN_VERSION/cosign-linux-amd64"
            echo "${COSIGN_SHA256}  /tmp/cosign" | sha256sum -c -   # stop if the binary isn't the expected one
            chmod +x /tmp/cosign
            aws ecr get-login-password --region "$AWS_REGION" | /tmp/cosign login -u AWS --password-stdin "$ECR_REGISTRY"
            /tmp/cosign verify --key "$COSIGN_KEY" --insecure-ignore-tlog=true "$ECR_REGISTRY/$ECR_REPO:$IMAGE_TAG" >/dev/null
          '''
        }
      }
    }

    // update the gitops repo with the new image tag (only on stage/prod)
    stage('Update CD repo') {
      when { anyOf { branch 'stage'; branch 'production' } }
      steps {
        container('jnlp') {
          withCredentials([usernamePassword(credentialsId: 'gitlab-cd-write',
                                            usernameVariable: 'GIT_USER',
                                            passwordVariable: 'GIT_TOKEN')]) {
            sh '''
              set -eu
              ENV=$([ "$BRANCH_NAME" = "production" ] && echo prod || echo stage)
              ENV_DIR="envs/$ENV"

              rm -rf cd
              git clone "http://$GIT_USER:$GIT_TOKEN@$CD_REPO" cd
              cd cd
              sed -i "s/^  tag: .*/  tag: $IMAGE_TAG/" "$ENV_DIR/values.yaml"

              git config user.email "jenkins@ci"
              git config user.name  "jenkins"
              if git diff --quiet; then echo "$ENV already at $IMAGE_TAG"; exit 0; fi
              git commit -am "$ENV: image $IMAGE_TAG"
              git pull --rebase origin main
              git push origin main
            '''
          }
        }
      }
    }
  }

  post {
    failure { // failed build (red) 
      slackSend color: 'danger',
        message: " *${env.JOB_NAME}* #${env.BUILD_NUMBER} failed (${env.BRANCH_NAME}) — ${env.BUILD_URL}"
    }
    fixed {   // first green build after a red one
      slackSend color: 'good',
        message: " *${env.JOB_NAME}* is back to normal (${env.BRANCH_NAME}) — ${env.BUILD_URL}"
    }
    success {
      script {
        // only announce real releases, not every MR build
        if (env.BRANCH_NAME in ['main', 'stage', 'production']) {
          slackSend color: 'good',
            message: "*${env.JOB_NAME}* ${env.BRANCH_NAME}: `${env.IMAGE_TAG}` done — ${env.BUILD_URL}"
        }
      }
    }
  }
}