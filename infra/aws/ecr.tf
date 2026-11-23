# WIZ-23: one ECR repository per deployable image. The deploy workflow pushes <git sha> and
# latest tags; untagged layers and old images are expired.

locals {
  images = toset(["api", "admin"])
}

resource "aws_ecr_repository" "app" {
  for_each             = local.images
  name                 = "wizbot/${each.key}"
  image_tag_mutability = "MUTABLE" # the latest tag moves on every deploy

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  for_each   = aws_ecr_repository.app
  repository = each.value.name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Drop untagged images after 7 days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep the 30 most recent images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 30
        }
        action = { type = "expire" }
      },
    ]
  })
}
