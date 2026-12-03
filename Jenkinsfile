pipeline {
    agent { label 'jenkins-agent-01' }

    options {
        disableConcurrentBuilds()
        skipDefaultCheckout()
        timeout(time: 45, unit: 'MINUTES')
    }

    parameters {
        booleanParam(name: 'DEPLOY', defaultValue: false, description: 'Deploy the build with a 10% canary')
        string(name: 'RELEASE_BUCKET', defaultValue: 'petclinic-431445718171-us-east-2-an',
               description: 'S3 bucket configured as release_bucket_name in Terraform')
        string(name: 'RELEASE_PREFIX', defaultValue: 'petclinic/',
               description: 'S3 prefix configured as release_artifact_prefix in Terraform')
        string(name: 'RELEASE_RULE_ARN', defaultValue: '', description: 'Terraform output petclinic_release_rule_arn')
        string(name: 'PUBLIC_URL', defaultValue: '', description: 'Petclinic base URL, required for HTTPS')
    }

    environment {
        AWS_REGION = 'us-east-2'
        AWS_ACCOUNT_ID = '431445718171'
        BASE_ASG = 'petclinic_app_asg'
        AWS_PAGER = ''
        AWS_RETRY_MODE = 'standard'
        AWS_MAX_ATTEMPTS = '4'
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }

        stage('Build and test') {
            steps {
                sh '''#!/usr/bin/env bash
                    set -euo pipefail
                    bash ./mvnw -B -ntp clean verify "-Dtest=*,!MySqlIntegrationTests,!PostgresIntegrationTests"
                    shopt -s nullglob
                    jars=(target/spring-petclinic-*.jar)
                    if [[ "${#jars[@]}" -ne 1 ]]; then
                        echo "Expected one executable Petclinic JAR" >&2
                        exit 1
                    fi
                    mkdir -p target/jenkins
                    cp "${jars[0]}" target/jenkins/app.jar
                '''
                archiveArtifacts artifacts: 'target/jenkins/app.jar', fingerprint: true
            }
            post {
                always {
                    junit testResults: 'target/surefire-reports/*.xml', allowEmptyResults: true
                }
            }
        }

        stage('Blue-green deployment') {
            when {
                expression { params.DEPLOY }
            }
            steps {
                sh '''#!/usr/bin/env bash
                    set -euo pipefail
                    python3 -u deploy/scripts/blue-green.py target/jenkins/app.jar "$(git rev-parse HEAD)"
                '''
            }
        }
    }
}
