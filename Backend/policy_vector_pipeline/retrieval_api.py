# retrieval_api_updated.py
import os
import logging
from typing import Optional
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import chromadb
from chromadb.utils import embedding_functions
from dotenv import load_dotenv
from google import genai
from google.genai.errors import APIError
from db import fetch_policy_metadata  # function to get SQL metadata for a policy

# -------------------------
# Load environment
# -------------------------
load_dotenv()
logger = logging.getLogger(__name__)

# -------------------------
# Config
# -------------------------
CHROMA_DIR = os.getenv("CHROMA_DIR", "./chroma_store")
CHROMA_COLLECTION = os.getenv("CHROMA_COLLECTION", "policy_docs")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DEFAULT_TOP_K = int(os.getenv("TOP_K", "3"))
MAX_PROMPT_CHARS = int(os.getenv("MAX_PROMPT_CHARS", "3000"))

# -------------------------
# FastAPI app & models
# -------------------------
app = FastAPI(title="Policy Retrieval + Gemini API")

class QueryRequest(BaseModel):
    user_id: int
    query: str
    top_k: Optional[int] = DEFAULT_TOP_K

class QueryResponse(BaseModel):
    answer: str
    sources: list
    raw_gemini_response: dict

# -------------------------
# Chroma client init
# -------------------------
chroma_client = chromadb.PersistentClient(path=CHROMA_DIR)
embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction("all-MiniLM-L6-v2")
collection = chroma_client.get_or_create_collection(
    name=CHROMA_COLLECTION,
    embedding_function=embedding_fn
)

# -------------------------
# Gemini client init
# -------------------------
gemini_client = genai.Client()  # reads GEMINI_API_KEY from env

# -------------------------
# Helpers
# -------------------------
def build_prompt(query: str, chunks: list):
    header = (
        "You answer questions about insurance policies. Use the supplied sources for claims "
        "about the user's own policies. If the sources do not answer the question, say so and "
        "offer general insurance information where helpful. Cite only supplied sources.\n\n"
    )
    context_pieces = []
    total_chars = 0
    for idx, chunk in enumerate(chunks):
        # Prioritize metadata documents
        doc_type = chunk['metadata'].get('type', 'pdf')
        source_label = f"Metadata" if doc_type == "metadata" else f"File: {chunk['metadata'].get('file', 'unknown')}"
        piece = f"[Source {idx+1}] {source_label} | Policy: {chunk['metadata'].get('policy_id')}\n{chunk['document']}\n---\n"
        if total_chars + len(piece) > MAX_PROMPT_CHARS:
            break
        context_pieces.append(piece)
        total_chars += len(piece)
    context = "\n".join(context_pieces).strip() or "No policy sources are available."
    prompt = f"{header}CONTEXT:\n{context}\n\nUser question: {query}\n\nAnswer concisely and cite sources like [Source 1], [Source 2]."
    return prompt

def call_gemini(prompt: str):
    try:
        response = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
    except APIError as error:
        logger.warning("Gemini request failed with status %s", error.code)
        raise HTTPException(status_code=502, detail="The chatbot could not generate an answer. Please try again.") from None
    answer = response.text
    if not answer or not answer.strip():
        raise HTTPException(status_code=502, detail="The chatbot returned no answer. Try rephrasing your question.")
    return {"text": answer.strip(), "response_obj": response.model_dump(mode="json")}

# -------------------------
# API Endpoint
# -------------------------
@app.post("/query", response_model=QueryResponse)
def query_endpoint(body: QueryRequest):
    if not body.query or not body.user_id:
        raise HTTPException(status_code=400, detail="user_id and query are required")

    # -------------------------
    # 1) Fetch SQL metadata (if any)
    # -------------------------
    try:
        metadata_docs = fetch_policy_metadata(body.user_id)
        metadata_chunks = []
        for meta in metadata_docs:
            text_doc = (
                f"Policy Name: {meta['policyName']}\n"
                f"Policy Number: {meta['policyNumber']}\n"
                f"Insurance Company: {meta['insuranceCompany']}\n"
                f"Policy Type: {meta['policyType']}\n"
                f"Premium: {meta['premiumAmount']} ({meta['premiumFrequency']})\n"
                f"Coverage: {meta['coverageAmount']}\n"
                f"Status: {meta['status']}\n"
                f"Start Date: {meta['startDate']}\n"
                f"End Date: {meta['endDate']}\n"
            )
            metadata_chunks.append({
                "document": text_doc,
                "metadata": {"policy_id": meta['id'], "user_id": body.user_id, "type": "metadata"}
            })
    except Exception as e:
        print("[DEBUG] Failed to fetch SQL metadata:", e)
        metadata_chunks = []

    # -------------------------
    # 2) Semantic search in Chroma for PDF chunks
    # -------------------------
    pdf_chunks = []
    if metadata_chunks:
        policy_ids = [chunk["metadata"]["policy_id"] for chunk in metadata_chunks]
        try:
            results = collection.query(
                query_texts=[body.query],
                n_results=body.top_k,
                where={"$and": [
                    {"user_id": body.user_id},
                    {"policy_id": {"$in": policy_ids}},
                    {"type": "pdf"},
                ]},
                include=["documents", "metadatas"],
            )
        except Exception:
            logger.exception("Chroma query failed")
            raise HTTPException(status_code=500, detail="The chatbot could not search policy documents.") from None
        pdf_chunks = [
            {"document": document, "metadata": metadata}
            for document, metadata in zip(results["documents"][0], results["metadatas"][0])
        ]

    # -------------------------
    # 3) Combine metadata + PDF chunks
    # -------------------------
    combined_chunks = metadata_chunks + pdf_chunks
    # -------------------------
    # 4) Build prompt & call Gemini
    # -------------------------
    prompt = build_prompt(body.query, combined_chunks)
    gemini_resp = call_gemini(prompt)

    # -------------------------
    # 5) Prepare sources list
    # -------------------------
    sources = [
        {
            "source_index": idx + 1,
            "policy_id": chunk["metadata"].get("policy_id"),
            "file": chunk["metadata"].get("file"),
            "type": chunk["metadata"].get("type")
        }
        for idx, chunk in enumerate(combined_chunks[:body.top_k])
    ]

    # -------------------------
    # 6) Return response
    # -------------------------
    return {
        "answer": gemini_resp["text"],
        "sources": sources,
        "raw_gemini_response": gemini_resp["response_obj"]
    }
