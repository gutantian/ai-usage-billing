terraform {
  required_version = ">= 1.6"

  required_providers {
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.33"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 2.16"
    }
  }

  # ── 远程 state（HCP Terraform）迁移说明 ────────────────────────────────────
  # 当前先本地 state（便于本地 validate/plan 验证）。迁到 HCP Terraform（免费版
  # 500 个受管资源内，无需云厂商账号）：
  #   1) terraform login
  #      浏览器授权后 token 自动写入 ~/.terraform.d/credentials.tfrc.json
  #      （Windows 侧：%APPDATA%\terraform.d\credentials.tfrc.json）
  #   2) 取消下方 cloud block 注释，改成你的 organization 与 workspace 名
  #   3) terraform init -migrate-state
  #      本地 state 会迁移到云端；成功后本地不再有 terraform.tfstate，
  #      .terraform/terraform.tfstate 只是后端配置缓存。
  # 参考笔记（仓库外）：D:\work_space\lot_flare\terraform-004-环境准备.md
  # （Terraform 004 课程笔记：HCP 开通步骤、cloud block 写法、workspace 与
  #   CLI-driven workflow 的考点记录）
  #
  # cloud {
  #   organization = "your-org"
  #   workspaces {
  #     name = "jifei-local-k3d"
  #   }
  # }
}
