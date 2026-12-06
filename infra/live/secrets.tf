# Pinecone API key. Terraform owns the secret container only; the value is set
# out of band so it never lands in state:
#   aws secretsmanager put-secret-value --secret-id saudi-labor-law-rag-agent/pinecone-api-key --secret-string '<key>'
resource "aws_secretsmanager_secret" "pinecone_api_key" {
  name        = "${local.name}/pinecone-api-key"
  description = "Pinecone API key (plain string) for the labor law index."
}

# LangSmith API key for tracing. Same out-of-band pattern as the Pinecone key:
#   aws secretsmanager put-secret-value --secret-id saudi-labor-law-rag-agent/langsmith-api-key --secret-string '<key>'
# Until a value is set the chat Lambda starts with tracing off.
resource "aws_secretsmanager_secret" "langsmith_api_key" {
  name        = "${local.name}/langsmith-api-key"
  description = "LangSmith API key (plain string) for tracing chat runs."
}
