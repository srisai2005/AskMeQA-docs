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

# ─────────────────────────────────────────────────────────────────────────
# Setup
# ─────────────────────────────────────────────────────────────────────────
load_dotenv()

st.set_page_config(
    page_title="AskMyDocs",
    page_icon="📄",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Streamlit Community Cloud stores secrets in st.secrets, not OS env vars.
# This bridges them into os.environ so the os.getenv() calls below work
# the same way whether running on Azure App Service or Streamlit Cloud.
try:
    for key, value in st.secrets.items():
        os.environ.setdefault(key, str(value))
except Exception:
    pass

search_endpoint = os.getenv("AZURE_SEARCH_ENDPOINT")
search_key = os.getenv("AZURE_SEARCH_KEY")
index_name = os.getenv("AZURE_SEARCH_INDEX")

required_vars = [
    "AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_KEY", "AZURE_SEARCH_INDEX",
    "AZURE_OPENAI_KEY", "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT", "AZURE_OPENAI_API_VERSION"
]
missing = [v for v in required_vars if not os.getenv(v)]

# ─────────────────────────────────────────────────────────────────────────
# Styling
# ─────────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
    .block-container { padding-top: 2rem; max-width: 900px; }

    h1 { font-weight: 800; letter-spacing: -0.5px; }

    .subtitle { color: #6b7280; font-size: 1.02rem; margin-top: -0.6rem; margin-bottom: 1.8rem; }

    .step-header {
        display: flex; align-items: center; gap: 0.55rem;
        font-weight: 700; font-size: 1.05rem; margin-bottom: 0.6rem;
    }
    .step-badge {
        display: inline-flex; align-items: center; justify-content: center;
        width: 26px; height: 26px; border-radius: 50%;
        background: #4f46e5; color: white; font-size: 0.85rem; font-weight: 700;
        flex-shrink: 0;
    }
    .step-badge.done { background: #16a34a; }

    .doc-chip {
        display: inline-flex; align-items: center; gap: 0.4rem;
        background: #eef2ff; color: #4338ca; border: 1px solid #c7d2fe;
        padding: 0.3rem 0.75rem; border-radius: 999px;
        font-size: 0.85rem; font-weight: 600; margin: 0.15rem 0.3rem 0.15rem 0;
    }
    .source-chip {
        display: inline-flex; align-items: center; gap: 0.35rem;
        background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0;
        padding: 0.25rem 0.65rem; border-radius: 999px;
        font-size: 0.8rem; font-weight: 600;
    }

    div[data-testid="stFileUploader"] { border-radius: 10px; }

    .stButton > button {
        border-radius: 8px; font-weight: 600; padding: 0.5rem 1.2rem;
    }
    .stButton > button[kind="primary"] { background: #4f46e5; border-color: #4f46e5; }
    .stButton > button[kind="primary"]:hover { background: #4338ca; border-color: #4338ca; }

    section[data-testid="stSidebar"] { background: #fafafa; }
    section[data-testid="stSidebar"] * { color: #000000 !important; }
</style>
""", unsafe_allow_html=True)

if missing:
    st.error(
        "⚠️ Missing environment variable(s): **" + ", ".join(missing) +
        "**. Set these in Azure App Service → Environment variables, then restart the app."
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
if "chat_history" not in st.session_state:
    st.session_state.chat_history = []


def safe_id_prefix(filename):
    name = os.path.splitext(filename)[0]
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def extract_and_chunk(uploaded_file, progress_cb=None):
    doc = fitz.open(stream=uploaded_file.read(), filetype="pdf")
    text = ""
    total_pages = len(doc)
    for i, page in enumerate(doc):
        text += page.get_text()
        try:
            pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            ocr_text = pytesseract.image_to_string(img)
            text += "\n" + ocr_text
        except Exception:
            pass
        if progress_cb:
            progress_cb((i + 1) / max(total_pages, 1))
    doc.close()
    chunks = [text[i:i + 1000] for i in range(0, len(text), 1000)]
    return chunks


def index_pdf(uploaded_file, search_client, progress_cb=None):
    chunks = extract_and_chunk(uploaded_file, progress_cb=progress_cb)
    prefix = safe_id_prefix(uploaded_file.name)
    documents = [
        {"id": f"{prefix}_{i}", "content": chunk, "source": uploaded_file.name}
        for i, chunk in enumerate(chunks)
    ]
    if documents:
        search_client.upload_documents(documents)
    return len(chunks)


search_client = SearchClient(
    endpoint=search_endpoint,
    index_name=index_name,
    credential=AzureKeyCredential(search_key)
)

# ─────────────────────────────────────────────────────────────────────────
# Sidebar
# ─────────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("### 📚 Session status")
    if st.session_state.indexed_sources:
        st.markdown("**Indexed documents:**")
        for name in st.session_state.indexed_sources:
            st.markdown(f'<span class="doc-chip">📄 {name}</span>', unsafe_allow_html=True)
        st.markdown("")
        st.markdown(f"**{len(st.session_state.chat_history)}** question(s) asked this session")
        st.divider()
        if st.button("🔄 Start over", use_container_width=True):
            st.session_state.indexed_sources = []
            st.session_state.chat_history = []
            st.rerun()
    else:
        st.caption("No documents indexed yet. Upload two PDFs to get started.")

    st.divider()
    st.caption(
        "Answers are generated only from the content of your two uploaded PDFs "
        "(including OCR'd text from embedded images)."
    )

# ─────────────────────────────────────────────────────────────────────────
# Header
# ─────────────────────────────────────────────────────────────────────────
st.title("📄 AskMyDocs")
st.markdown(
    '<p class="subtitle">Upload two PDFs and ask anything — the answer is pulled from '
    'whichever document is most relevant.</p>',
    unsafe_allow_html=True,
)

# ─────────────────────────────────────────────────────────────────────────
# Step 1 — Upload & index
# ─────────────────────────────────────────────────────────────────────────
step1_done = bool(st.session_state.indexed_sources)

st.markdown(
    f'<div class="step-header"><span class="step-badge {"done" if step1_done else ""}">'
    f'{"✓" if step1_done else "1"}</span> Upload your PDFs</div>',
    unsafe_allow_html=True,
)

if not step1_done:
    col1, col2 = st.columns(2)
    with col1:
        pdf_one = st.file_uploader("First PDF", type="pdf", key="pdf_one")
    with col2:
        pdf_two = st.file_uploader("Second PDF", type="pdf", key="pdf_two")

    if pdf_one and pdf_two:
        if st.button("⚡ Index both PDFs", type="primary"):
            progress_area = st.container()
            with progress_area:
                bar1_label = st.empty()
                bar1 = st.progress(0)
                bar1_label.markdown(f"Reading **{pdf_one.name}**…")
                count_one = index_pdf(pdf_one, search_client, progress_cb=lambda p: bar1.progress(p))

                bar2_label = st.empty()
                bar2 = st.progress(0)
                bar2_label.markdown(f"Reading **{pdf_two.name}**…")
                count_two = index_pdf(pdf_two, search_client, progress_cb=lambda p: bar2.progress(p))

            st.session_state.indexed_sources = [pdf_one.name, pdf_two.name]
            st.success(
                f"✅ Indexed **{count_one}** chunks from **{pdf_one.name}** "
                f"and **{count_two}** chunks from **{pdf_two.name}**"
            )
            st.rerun()
    elif pdf_one or pdf_two:
        st.info("👆 Upload the second PDF, then click **Index both PDFs** to continue.")
    else:
        st.info("👆 Upload two PDFs to unlock the Q&A step below.")
else:
    chips = " ".join(f'<span class="doc-chip">📄 {n}</span>' for n in st.session_state.indexed_sources)
    st.markdown(chips, unsafe_allow_html=True)
    st.caption("Documents are indexed and ready. Use **Start over** in the sidebar to swap them out.")

st.markdown("<br>", unsafe_allow_html=True)

# ─────────────────────────────────────────────────────────────────────────
# Step 2 — Ask questions
# ─────────────────────────────────────────────────────────────────────────
st.markdown(
    f'<div class="step-header"><span class="step-badge">2</span> Ask a question</div>',
    unsafe_allow_html=True,
)

if not step1_done:
    st.caption("This step unlocks once both PDFs are indexed above.")
else:
    # Replay chat history
    for entry in st.session_state.chat_history:
        with st.chat_message("user"):
            st.write(entry["question"])
        with st.chat_message("assistant"):
            st.write(entry["answer"])
            if entry["sources_used"]:
                chips = " ".join(
                    f'<span class="source-chip">📎 {s}</span>' for s in entry["sources_used"]
                )
                st.markdown(chips, unsafe_allow_html=True)
            with st.expander("View retrieved context"):
                st.text(entry["context_preview"])

    question = st.chat_input("Type your question here...")

    if question:
        with st.chat_message("user"):
            st.write(question)

        with st.chat_message("assistant"):
            with st.spinner("Searching your documents and drafting an answer..."):
                current_sources = set(st.session_state.indexed_sources)

                all_chunks = list(search_client.search(search_text="*", top=1000))
                own_chunks = [r for r in all_chunks if r["source"] in current_sources]

                question_words = set(re.findall(r"[a-zA-Z]+", question.lower()))
                scores = {}
                content_by_source = {}
                for r in own_chunks:
                    src = r["source"]
                    content_by_source.setdefault(src, []).append(r["content"])
                    chunk_words = set(re.findall(r"[a-zA-Z]+", r["content"].lower()))
                    overlap = len(question_words & chunk_words)
                    scores[src] = scores.get(src, 0) + overlap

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
                answer = response.choices[0].message.content

            st.write(answer)
            if sources_used:
                chips = " ".join(f'<span class="source-chip">📎 {s}</span>' for s in sources_used)
                st.markdown(chips, unsafe_allow_html=True)
            with st.expander("View retrieved context"):
                st.text(context[:3000] + ("…" if len(context) > 3000 else ""))

        st.session_state.chat_history.append({
            "question": question,
            "answer": answer,
            "sources_used": sources_used,
            "context_preview": context[:3000] + ("…" if len(context) > 3000 else ""),
        })
