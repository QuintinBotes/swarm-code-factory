# main.tf — prod environment composition.
#
# HA-leaning tier: a large primary node (Postgres/pgvector + MinIO +
# the full compose stack) plus a second reserved-capacity node on the
# same private network, a floating IP for zero-downtime primary
# replacement, large volumes, and delete protection hard-enforced. See
# variables.tf for the honest caveat on what "HA-leaning" does and does
# not mean today, and infra/README.md for the shared conventions this
# composition follows (naming, tagging, secrets).

locals {
  environment = "prod"

  baseline_tags = merge(
    {
      project     = var.project
      environment = local.environment
      managed_by  = "opentofu"
    },
    var.tags,
  )

  name_prefix = "${var.project}-${local.environment}"
}

module "control_plane" {
  source = "../../modules/hetzner-control-plane"

  name_prefix = local.name_prefix
  labels      = local.baseline_tags

  location     = var.hcloud_location
  network_zone = var.network_zone

  server_count = var.server_count
  server_type  = var.server_type

  ssh_public_keys          = var.ssh_public_keys
  enable_delete_protection = var.enable_delete_protection

  admin_ssh_cidrs = var.admin_ssh_cidrs

  postgres_volume_size = var.postgres_volume_size
  minio_volume_size    = var.minio_volume_size

  enable_floating_ip = var.enable_floating_ip

  scf_repo_url      = var.forge_repo_url != null ? var.forge_repo_url : var.scf_repo_url
  scf_repo_ref      = var.forge_repo_ref != null ? var.forge_repo_ref : var.scf_repo_ref
  compose_autostart = var.compose_autostart
}

module "cloudflare" {
  source = "../../modules/cloudflare"

  account_id  = var.cloudflare_account_id
  zone_id     = var.cloudflare_zone_id
  domain      = var.domain
  name_prefix = local.name_prefix

  # The shared Tofu state bucket is bootstrapped exactly once, out of
  # band — never from a per-env apply. See infra/README.md step 1.
  create_state_bucket = false

  enable_tunnel = var.enable_tunnel
  # Prefer the floating IP (stable across primary replacement) as the
  # non-tunnel origin fallback; otherwise fall back to the primary's IP.
  origin_ipv4 = var.enable_tunnel ? null : coalesce(module.control_plane.floating_ip, module.control_plane.primary_ipv4)
}

# Variables named before the rename are still read until 0.2.0; plan warns while one is set.
check "legacy_repo_variables" {
  assert {
    condition     = var.forge_repo_url == null && var.forge_repo_ref == null
    error_message = "forge_repo_url and forge_repo_ref are deprecated, use scf_repo_url and scf_repo_ref (removed in 0.2.0)."
  }
}
