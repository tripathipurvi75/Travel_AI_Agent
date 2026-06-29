import os
from dotenv import load_dotenv
from tavily import TavilyClient

load_dotenv()

client = TavilyClient(api_key=os.getenv("TAVILY_API_KEY"))


def tavily_search(query):
    response = client.search(query=query, max_results=5)

    results = []
    # Aligned correctly with the rest of the function block
    for i, r in enumerate(response["results"], 1):
        title = r.get("title", "Unknown")
        url = r.get("url", "")
        snippet = r.get("content", "").strip()

        # Keep only the first 300 characters to avoid a wall of text
        if len(snippet) > 300:
            snippet = snippet[:300].rsplit(" ", 1)[0] + "..."

        results.append(f"{i}. **{title}**\n   {url}\n   {snippet}\n")

    # Placed outside the loop so it returns after processing all results
    return "\n\n".join(results)
