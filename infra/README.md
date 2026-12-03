# Petclinic development infrastructure

The public ALB forwards traffic to Petclinic on port 8080. Set an existing ACM certificate ARN to serve HTTPS and redirect HTTP clients. The Auto Scaling group uses private subnets, and the RDS PostgreSQL instance uses separate database subnets. The instances register with Systems Manager through the VPC's NAT gateway.

## Before planning

- Use Terraform 1.10 or later and AWS credentials for the target account. The default region is `us-east-2`.
- Use an existing Petclinic AMI owned by that account. Set `petclinic_ami_name` and `instance_type` if you use a different image or architecture. The AMI must have cloud-init, Python 3.8 or later, curl, GnuPG, SSM Agent, and the `petclinic.service` unit. Bootstrap installs AWS CLI v2 if it is missing. The service should run the JAR at `/opt/petclinic/app.jar` so the existing deployment script can replace it.
- Use an existing private, versioned S3 state bucket. The Terraform execution role needs access to the state object and its `.tflock` companion. Use a separate state key per environment.

Run from the repository root with the state bucket and key in [backend.tf](backend.tf). The Petclinic workflow uses the same state at `s3://terraform-backend-mohit/petclinic/terraform.tfstate`.

```sh
terraform -chdir=infra init -input=false -lockfile=readonly
terraform -chdir=infra validate
terraform -chdir=infra plan
```

If you already have local state for these resources, use `terraform -chdir=infra init -migrate-state` to move that state to the S3 key before planning.

## Run the GitHub Actions infrastructure workflow

[Petclinic Terraform](../.github/workflows/terraform-petclinic.yml) calls the Enterprise Mobility Terraform workflow at a pinned commit. It checks out this repository and runs Terraform from `infra/` on `main`.

1. Create the `petclinic` and `petclinic-apply` GitHub environments. Restrict `petclinic-apply` to `main` and set required reviewers before using it.
2. Add an `AWS_ROLE_ARN` configuration variable to each GitHub environment. Scope the plan role to infrastructure reads, state reads and locking, and writing saved plans. Scope the apply role to the resources it manages, reading saved plans, and reading, writing, and locking state. Limit S3 access to listing the relevant bucket prefixes and accessing the state object, its `.tflock` key, and the private `pipeline-plans-petclinic/petclinic/` prefix in the backend bucket.
3. Trust the GitHub OIDC provider with `aud` set to `sts.amazonaws.com` and a `sub` matching the caller repository and that role's environment. For GitHub's default immutable subject format, the two subjects are `repo:mreddi8997@222082449/Application-enterprise@1444684641:environment:petclinic` and `repo:mreddi8997@222082449/Application-enterprise@1444684641:environment:petclinic-apply`.
4. Set optional Terraform values in the `TERRAFORM_TFVARS_JSON` configuration variable in the `petclinic` GitHub environment. For an S3-based application deployment, use `{"release_bucket_name":"petclinic-431445718171-us-east-2-an"}` if you plan to reuse the existing Petclinic release bucket. Add `route53_alias` or `alb_certificate_arn` there if Terraform should manage DNS or HTTPS for this deployment. Keep database credentials in Secrets Manager.
5. Run **Actions → Petclinic Terraform → Run workflow** with **apply** unchecked for the first plan. To deploy, run the workflow with **apply** checked, review that run's plan, and approve `petclinic-apply`. The apply job verifies the S3 plan checksum and applies the saved plan from that run.

Each Petclinic plan saves `tfplan.json` beside `tfplan` under the same run ID, attempt, and commit in S3. The GitHub Actions run summary lists how many resources Terraform would add, change, and destroy, along with the S3 URI for the JSON. Reviewers need `s3:GetObject` on the saved JSON. Keep the file private because Terraform's JSON export can include sensitive values.

## Initialize PostgreSQL and deploy

1. After the infrastructure is provisioned, use the `rds_endpoint`, `rds_database_name`, and `rds_master_secret_arn` outputs to connect as an administrator from a host with database access. An SSM session through a Petclinic instance can reach the private RDS endpoint. Retrieve the master secret with your operator credentials.
2. Have a database owner run the Petclinic [schema](../src/main/resources/db/postgres/schema.sql) and [seed data](../src/main/resources/db/postgres/data.sql) scripts. Create a separate application login with schema access, table permissions for the application, and sequence access. The application disables SQL initialization on startup so the runtime login needs no DDL permissions.
3. Populate the secret identified by `petclinic_database_secret_arn` in Secrets Manager with the application login's `username` and `password` as JSON string fields. The instance role reads this secret on each service start. Petclinic uses the `postgres` profile and verifies the RDS server certificate.
4. If the SSM deployment downloads from S3, set `release_bucket_name` and, if needed, `release_artifact_prefix` before planning. The default prefix is `petclinic/`, matching the release export in `buildspec.yaml`. If that bucket uses a customer-managed KMS key for the artifacts, the instance role also needs decrypt access to that key. Deploy with the existing SSM workflow, which restarts `petclinic.service`, and check that the ALB target is healthy.

## Jenkins blue-green releases

1. Keep the existing values in `TERRAFORM_TFVARS_JSON` and set `release_bucket_name` to `petclinic-431445718171-us-east-2-an`. The default `release_artifact_prefix` is `petclinic/`. Plan and apply with **Petclinic Terraform**. Review the launch template, the release rule changing to `/*`, and the Jenkins instance profile. If the artifact bucket uses a customer-managed KMS key, grant the Jenkins role encrypt access and the Petclinic instance role decrypt access.
2. Verify the EC2 instance behind `jenkins-agent-01`. Associate the `petclinic_jenkins_instance_profile` Terraform output with that instance. With no existing profile, run `aws ec2 associate-iam-instance-profile --region us-east-2 --instance-id INSTANCE_ID --iam-instance-profile Name=PROFILE_NAME`. On the node, run `aws sts get-caller-identity` as the Jenkins agent user to verify the role in account `431445718171`. Install Bash, Git, JDK 21, Python 3.11 or later, and AWS CLI v2 on the agent. Use this deployment profile on an agent that runs trusted jobs.
3. Create a Jenkins **Pipeline** job with **Pipeline script from SCM**. Use Git with `https://github.com/mreddi8997/Application-enterprise.git`, branch `*/main`, and script path `Jenkinsfile`. The Jenkinsfile selects the node label. The Maven stage follows the CodeBuild test selection and excludes the two database container integration suites.
4. Run the job with `DEPLOY` unchecked first to verify checkout, tests, and the archived JAR. For a release, select `DEPLOY` and set `RELEASE_RULE_ARN` from the `petclinic_release_rule_arn` output. Keep `RELEASE_BUCKET` and `RELEASE_PREFIX` aligned with Terraform. If the active listener uses HTTPS, set `PUBLIC_URL` to the working HTTPS hostname. HTTP defaults to the ALB DNS name.

Each deployment writes a unique S3 key and verifies the JAR's SHA-256 checksum on every green instance. An Auto Scaling launch hook holds each instance while bootstrap installs the release and verifies `/vets.html`. Jenkins assigns 10% of traffic only after all green targets become healthy. The ten-minute canary checks target health, probes the ALB, and checks CloudWatch for green responses. Green must serve at least one HTTP 2xx response and have zero target 5xx or target connection errors. The pipeline allows up to two additional minutes for CloudWatch delivery. Successful promotion sends green 100% and retains the previous group at 0%. Failure restores the previous routing before removing the failed candidate.

Terraform owns the rule and its conditions. Jenkins owns the target group weights. Changing the listener, for example to enable HTTPS, replaces the rule and initially routes to the Terraform target group. Configure HTTPS before a release or plan the traffic transition if a release is already active. To roll back manually, set the previous healthy target group to weight 100 and the current group to weight 0 on the release rule. Use that rollback if a hard loss of the Jenkins agent interrupts a traffic split. The baseline group stays available, and a successful release retires the older Jenkins group.

## Use a custom domain

To publish the ALB under a custom hostname, add this block to `infra/terraform.tfvars`. Use the ID of your existing public Route 53 hosted zone and a full DNS name within that zone.

```hcl
route53_alias = {
  hosted_zone_id = "Z0123456789EXAMPLE"
  record_name    = "petclinic.example.com"
}
```

Check that the domain is delegated to this public hosted zone. Terraform creates an `A` alias to the ALB and returns the URL in `petclinic_domain_url`. If the A record already exists, import it into the existing Terraform state before applying. Leave `route53_alias` unset to use the ALB URL directly.

### Reuse an ACM certificate

Add the ARN of your existing **Issued** ACM certificate to the same `infra/terraform.tfvars` file.

```hcl
alb_certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
```

The certificate must cover the hostname and be in the same AWS account and region as the ALB. Check the certificate in ACM in **US East (Ohio)** for the current configuration. Setting the ARN enables public port 443 on the ALB and redirects HTTP to HTTPS. The HTTPS listener forwards to the existing Petclinic target group.

If you manage the DNS record separately, set just `alb_certificate_arn` and keep the existing alias directed at this ALB. If a live record points to another ALB, verify the new ALB's listener and target health before switching the record. If Terraform will manage an existing HTTPS listener on this same ALB, import that listener at `module.alb.aws_lb_listener.petclinic_https_listener[0]` before applying.
