"""KnowledgeStack: a Bedrock Knowledge Base over the NCD text, stored in Amazon S3 Vectors.

S3 Vectors instead of OpenSearch Serverless: two short policy texts make a few dozen vectors,
and S3 Vectors bills only storage and queries (cents a month), while an OpenSearch Serverless
collection bills for always-on capacity. The trade-off is semantic search only (no hybrid
keyword search), which is fine here: retrieval only supplies context, the engine decides.

Fixed at creation (they can't change later without a new Knowledge Base):

* the index: float32, 1024 dimensions (Titan Text Embeddings V2), cosine distance;
  ``AMAZON_BEDROCK_TEXT`` and ``AMAZON_BEDROCK_METADATA`` are *non-filterable* metadata, as the
  Bedrock user guide requires for S3 Vectors (filterable metadata is limited per vector, and the
  chunk text alone would exceed it);
* chunking: fixed-size chunks of 300 tokens with 20% overlap. Each NCD criterion is a short
  paragraph, so 300 tokens keeps a criterion and its neighbours together.

Ingestion is a separate step after deploy: ``scripts/kb_sync.py`` (StartIngestionJob).
"""

from __future__ import annotations

from typing import Any

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_bedrock as bedrock
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3vectors as s3vectors
from constructs import Construct

from stacks.common import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL_ID, POLICY_TEXT_PREFIX

CHUNK_MAX_TOKENS = 300
CHUNK_OVERLAP_PERCENT = 20


class KnowledgeStack(Stack):
    def __init__(
        self, scope: Construct, construct_id: str, *, policies_bucket: s3.IBucket, **kwargs: Any
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vector_bucket = s3vectors.CfnVectorBucket(self, "VectorBucket")
        index = s3vectors.CfnIndex(
            self,
            "PolicyIndex",
            vector_bucket_arn=vector_bucket.attr_vector_bucket_arn,
            data_type="float32",
            dimension=EMBEDDING_DIMENSIONS,
            distance_metric="cosine",
            metadata_configuration=s3vectors.CfnIndex.MetadataConfigurationProperty(
                non_filterable_metadata_keys=["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]
            ),
        )

        embedding_model_arn = (
            f"arn:aws:bedrock:{self.region}::foundation-model/{EMBEDDING_MODEL_ID}"
        )
        # Only Bedrock, only for a knowledge base in this account (confused-deputy guard).
        knowledge_bases = f"arn:aws:bedrock:{self.region}:{self.account}:knowledge-base/*"
        role = iam.Role(
            self,
            "KnowledgeBaseRole",
            assumed_by=iam.ServicePrincipal(
                "bedrock.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": self.account},
                    "ArnLike": {"aws:SourceArn": knowledge_bases},
                },
            ),
        )
        role.add_to_policy(
            iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[embedding_model_arn])
        )
        policies_bucket.grant_read(role, f"{POLICY_TEXT_PREFIX}*")
        role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "s3vectors:PutVectors",
                    "s3vectors:GetVectors",
                    "s3vectors:DeleteVectors",
                    "s3vectors:QueryVectors",
                    "s3vectors:GetIndex",
                ],
                resources=[index.attr_index_arn],
            )
        )

        knowledge_base = bedrock.CfnKnowledgeBase(
            self,
            "PolicyKnowledgeBase",
            name="pa-policies",
            description="CMS NCD 240.4 and 240.2 text for the PA review agent",
            role_arn=role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="VECTOR",
                vector_knowledge_base_configuration=bedrock.CfnKnowledgeBase.VectorKnowledgeBaseConfigurationProperty(
                    embedding_model_arn=embedding_model_arn,
                    embedding_model_configuration=bedrock.CfnKnowledgeBase.EmbeddingModelConfigurationProperty(
                        bedrock_embedding_model_configuration=bedrock.CfnKnowledgeBase.BedrockEmbeddingModelConfigurationProperty(
                            dimensions=EMBEDDING_DIMENSIONS, embedding_data_type="FLOAT32"
                        )
                    ),
                ),
            ),
            storage_configuration=bedrock.CfnKnowledgeBase.StorageConfigurationProperty(
                type="S3_VECTORS",
                s3_vectors_configuration=bedrock.CfnKnowledgeBase.S3VectorsConfigurationProperty(
                    index_arn=index.attr_index_arn
                ),
            ),
        )
        # Bedrock checks the role's access when the knowledge base is created.
        knowledge_base.node.add_dependency(role)

        data_source = bedrock.CfnDataSource(
            self,
            "PolicyTextSource",
            knowledge_base_id=knowledge_base.attr_knowledge_base_id,
            name="ncd-text",
            data_deletion_policy="DELETE",
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="S3",
                s3_configuration=bedrock.CfnDataSource.S3DataSourceConfigurationProperty(
                    bucket_arn=policies_bucket.bucket_arn,
                    inclusion_prefixes=[POLICY_TEXT_PREFIX],
                ),
            ),
            vector_ingestion_configuration=bedrock.CfnDataSource.VectorIngestionConfigurationProperty(
                chunking_configuration=bedrock.CfnDataSource.ChunkingConfigurationProperty(
                    chunking_strategy="FIXED_SIZE",
                    fixed_size_chunking_configuration=bedrock.CfnDataSource.FixedSizeChunkingConfigurationProperty(
                        max_tokens=CHUNK_MAX_TOKENS, overlap_percentage=CHUNK_OVERLAP_PERCENT
                    ),
                )
            ),
        )

        self.knowledge_base_id = knowledge_base.attr_knowledge_base_id
        self.knowledge_base_arn = knowledge_base.attr_knowledge_base_arn
        CfnOutput(self, "KnowledgeBaseId", value=self.knowledge_base_id)
        CfnOutput(self, "DataSourceId", value=data_source.attr_data_source_id)
