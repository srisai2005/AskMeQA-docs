import os
import re
import io
import fitz
import pytesseract
from PIL import Image
import streamlit as st
from openai import AzureOpenAI
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient
from azure.search.documents.indexes.models import SearchIndex, SimpleField, SearchableField
from azure.core.credentials import AzureKeyCredential
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Streamlit Community Cloud stores secrets in st.secrets, not OS env vars.
# This bridges them into os.environ so the os.getenv() calls below work
# the same way whether running on Azure App Service or Streamlit Cloud.
try:
    for key, value in st.secrets.items():
        os.environ.setdefault(key, str(value))
except Exception:
    pass

# Azure AI Search setup
search_endpoint = os.getenv("AZURE_SEARCH_ENDPOINT")
search_key = os.getenv("AZURE_SEARCH_KEY")
index_name = os.getenv("AZURE_SEARCH_INDEX")

# Azure OpenAI setup — wrapped so a bad/missing env var shows a clear
# in-app error instead of crashing the whole server on every boot.
required_vars = [
    "AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_KEY", "AZURE_SEARCH_INDEX",
    "AZURE_OPENAI_KEY", "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT", "AZURE_OPENAI_API_VERSION"
]
missing = [v for v in required_vars if not os.getenv(v)]

if missing:
    st.error(
        "⚠️ Missing environment variable(s): " + ", ".join(missing) +
        ". Set these in Azure App Service → Environment variables, then restart the app."
    )
    st.stop()

try:
    openai_client = AzureOpenAI(
        api_key=os.getenv("AZURE_OPENAI_KEY"),
        azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
        api_version=os.getenv("AZURE_OPENAI_API_VERSION")
    )
except Exception as e:
    st.error(f"⚠️ Failed to initialize Azure OpenAI client: {e}")
    st.stop()

# Create search index (now with a "source" field so we know which PDF a chunk came from)
def create_index():
    index_client = SearchIndexClient(
        endpoint=search_endpoint,
        credential=AzureKeyCredential(search_key)
    )
    fields = [
        SimpleField(name="id", type="Edm.String", key=True),
        SearchableField(name="content", type="Edm.String"),
        SimpleField(name="source", type="Edm.String", filterable=True, facetable=True),
    ]
    index = SearchIndex(name=index_name, fields=fields)
    index_client.create_or_update_index(index)

if "index_created" not in st.session_state:
    try:
        create_index()
        st.session_state.index_created = True
    except Exception:
        st.session_state.index_created = True

if "indexed_sources" not in st.session_state:
    st.session_state.indexed_sources = []


def safe_id_prefix(filename):
    """Turn a filename into something safe to use inside a document id."""
    name = os.path.splitext(filename)[0]
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def extract_and_chunk(uploaded_file):
    doc = fitz.open(stream=uploaded_file.read(), filetype="pdf")
    text = ""
    for page in doc:
        # Real text layer (fast, accurate for actual selectable text)
        text += page.get_text()

        # OCR pass too — some content (like a pasted-in abstract paragraph)
        # can be embedded as a picture rather than real text, and would
        # otherwise be silently skipped.
        try:
            pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            ocr_text = pytesseract.image_to_string(img)
            text += "\n" + ocr_text
        except Exception:
            pass
    doc.close()
    chunks = [text[i:i + 1000] for i in range(0, len(text), 1000)]
    return chunks


def index_pdf(uploaded_file, search_client):
    chunks = extract_and_chunk(uploaded_file)
    prefix = safe_id_prefix(uploaded_file.name)
    documents = [
        {"id": f"{prefix}_{i}", "content": chunk, "source": uploaded_file.name}
        for i, chunk in enumerate(chunks)
    ]
    search_client.upload_documents(documents)
    return len(chunks)


# Streamlit UI
st.title("📄 AskMyDocs")
st.caption("Upload two PDFs. Ask anything — the answer is pulled from whichever document is most relevant.")

# Step 1 - Upload two PDFs
st.subheader("Step 1 — Upload your PDFs")
col1, col2 = st.columns(2)
with col1:
    pdf_one = st.file_uploader("Choose the first PDF", type="pdf", key="pdf_one")
with col2:
    pdf_two = st.file_uploader("Choose the second PDF", type="pdf", key="pdf_two")

search_client = SearchClient(
    endpoint=search_endpoint,
    index_name=index_name,
    credential=AzureKeyCredential(search_key)
)

if pdf_one and pdf_two:
    if st.button("Index both PDFs"):
        with st.spinner("Indexing both documents..."):
            count_one = index_pdf(pdf_one, search_client)
            count_two = index_pdf(pdf_two, search_client)
            st.session_state.indexed_sources = [pdf_one.name, pdf_two.name]
        st.success(
            f"✅ Indexed {count_one} chunks from **{pdf_one.name}** "
            f"and {count_two} chunks from **{pdf_two.name}**"
        )

if st.session_state.indexed_sources:
    st.info(f"Currently indexed: {', '.join(st.session_state.indexed_sources)}")

    # Step 2 - Ask a question
    st.subheader("Step 2 — Ask a question")
    question = st.text_input("Type your question here...")

    if st.button("Ask") and question:
        # Since these documents are small, retrieve ALL indexed chunks that
        # belong to this session's two files directly (search_text="*"),
        # rather than relying on relevance ranking — which can bury short
        # documents underneath other students' larger ones in the shared index.
        current_sources = set(st.session_state.indexed_sources)

        all_chunks = list(search_client.search(search_text="*", top=1000))
        own_chunks = [r for r in all_chunks if r["source"] in current_sources]

        # Simple keyword-overlap scoring per source document, so we can tell
        # which document is actually more relevant to this specific question
        # (rather than always blending both regardless of relevance).
        question_words = set(re.findall(r"[a-zA-Z]+", question.lower()))
        scores = {}
        content_by_source = {}
        for r in own_chunks:
            src = r["source"]
            content_by_source.setdefault(src, []).append(r["content"])
            chunk_words = set(re.findall(r"[a-zA-Z]+", r["content"].lower()))
            overlap = len(question_words & chunk_words)
            scores[src] = scores.get(src, 0) + overlap

        # Rank sources by relevance; if there's a clear winner, use just that
        # document's content, otherwise fall back to using both.
        ranked_sources = sorted(scores.items(), key=lambda x: x[1], reverse=True)

        if ranked_sources and ranked_sources[0][1] > 0 and (
            len(ranked_sources) == 1 or ranked_sources[0][1] > ranked_sources[1][1]
        ):
            sources_used = [ranked_sources[0][0]]
        else:
            sources_used = list(current_sources)

        context = " ".join(
            chunk for src in sources_used for chunk in content_by_source.get(src, [])
        )

        # Ask Azure OpenAI, grounded only in the retrieved context
        response = openai_client.chat.completions.create(
            model=os.getenv("AZURE_OPENAI_DEPLOYMENT"),
            messages=[
                {"role": "system", "content": (
                    "Answer only using the context below. If the context doesn't contain "
                    f"the answer, say so honestly.\n\nContext:\n{context}"
                )},
                {"role": "user", "content": question}
            ],
            max_tokens=300
        )

        st.write("**Answer:**")
        st.write(response.choices[0].message.content)

        if sources_used:
            st.caption(f"📎 Pulled from: {', '.join(sources_used)}")
elif pdf_one or pdf_two:
    st.warning("Please upload both PDFs, then click \"Index both PDFs\" to continue.")
