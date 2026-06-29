import os
import sys
import re
import json
import operator
from typing import TypedDict, Annotated

# Ensure utf-8 encoding for standard output (helps with terminal printing of special symbols if needed)
sys.stdout.reconfigure(encoding='utf-8')

import psycopg
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.postgres import PostgresSaver
from langchain_core.messages import (
    AnyMessage,
    HumanMessage,
    AIMessage,
    SystemMessage,
)
from langchain_groq import ChatGroq

from tools.tavily_tool import tavily_search
from tools.flight_tool import search_flights

from dotenv import load_dotenv
load_dotenv()

# Initialize ChatGroq LLM model
llm = ChatGroq(
    model="llama-3.3-70b-versatile"
)

DATABASE_URL = os.getenv("DATABASE_URL")

# ── State Management ──────────────────────────────────────────────────────────
class TravelState(TypedDict):
    messages: Annotated[list[AnyMessage], operator.add]
    user_query: str
    
    # Extracted fields
    origin_city: str
    destination: str
    duration: str
    budget: str
    currency: str
    travel_style: str
    
    # Sourced outputs
    transportation_results: str
    flight_results: str
    hotel_results: str
    
    # Sourced Destination Intelligence output (JSON string)
    destination_intelligence: str  
    
    itinerary: str
    llm_calls: int

# ── Extraction Agent (Currency & Intent Parsing) ──────────────────────────────
def extraction_agent(state: TravelState):
    query = state["user_query"]
    
    prompt = f"""You are a travel assistant's parsing engine. Parse the following user query:
"{query}"

Extract the following details as a JSON object:
- "origin_city": The starting city or location (default: "Not specified" if not mentioned, or try to infer from phrases like "from Delhi", "leaving from London", etc.).
- "destination": The target city/country/region to visit.
- "duration": The duration of the trip (e.g., "7 days", "weekend", "3 nights").
- "budget": The numeric budget value with currency identifier (e.g. "200000", "500").
- "currency": The detected currency. Must be one of: "INR", "USD", "EUR", "GBP", "AED". 
  Rules:
  - If the query mentions 'lakh', 'lakhs', '₹', 'INR', 'Rs', or 'rupees', currency is "INR".
  - If '$', 'USD', 'dollars', currency is "USD".
  - If '€', 'EUR', 'euro', 'euros', currency is "EUR".
  - If '£', 'GBP', 'pound', 'pounds', currency is "GBP".
  - If 'AED', 'dirham', 'dirhams', currency is "AED".
  - If no currency symbol or currency name is present but a raw number like "10000" or "under 20000" is given, check if it's an Indian context (e.g., Indian destinations, lakhs, etc.) or assume "INR" if context indicates Indian Rupee, otherwise default to "USD".
- "travel_style": Must be one of: "Budget", "Luxury", "Family", "Couple", "Solo", "Adventure", "Backpacking", "Business" (default: "Solo" or "Adventure" if unspecified, based on query context).

Respond ONLY with a valid JSON block enclosed in ```json and ```. Example:
```json
{{
  "origin_city": "Delhi",
  "destination": "Goa",
  "duration": "5 days",
  "budget": "50000",
  "currency": "INR",
  "travel_style": "Budget"
}}
```"""
    
    response = llm.invoke([
        SystemMessage(content="You are a precise JSON extractor. Do not write markdown intro/outro text, write only valid JSON blocks."),
        HumanMessage(content=prompt)
    ])
    
    content = response.content.strip()
    data = {}
    try:
        match = re.search(r'```(?:json)?\s*(.*?)\s*```', content, re.DOTALL | re.IGNORECASE)
        if match:
            json_str = match.group(1).strip()
        else:
            json_str = content
            
        start_idx = json_str.find('{')
        end_idx = json_str.rfind('}')
        if start_idx != -1 and end_idx != -1:
            json_str = json_str[start_idx:end_idx+1]
            
        data = json.loads(json_str)
    except Exception as e:
        print(f"Error parsing JSON in extraction_agent: {e}")
        
    return {
        "origin_city": data.get("origin_city", "Not specified"),
        "destination": data.get("destination", "Not specified"),
        "duration": data.get("duration", "7 Days"),
        "budget": data.get("budget", "Custom"),
        "currency": data.get("currency", "INR" if any(x in query.lower() for x in ["₹", "inr", "lakh", "lakhs", "rs", "rupee", "delhi", "mumbai", "goa", "jaipur"]) else "USD"),
        "travel_style": data.get("travel_style", "Solo"),
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── Transportation Agent ──────────────────────────────────────────────────────
def transportation_agent(state: TravelState):
    origin = state.get("origin_city", "Not specified")
    destination = state.get("destination", "Not specified")
    currency = state.get("currency", "INR")
    
    if destination == "Not specified":
        return {
            "transportation_results": "No destination specified for transportation planning.",
            "flight_results": "N/A"
        }
        
    flight_info = ""
    if origin != "Not specified":
        flight_info = search_flights(f"flights from {origin} to {destination}")
        
    search_query = f"transportation travel options from {origin} to {destination} train bus taxi road route price {currency}"
    search_results = tavily_search(search_query)
    
    prompt = f"""You are a Transportation Planning Agent. Analyze the travel options between '{origin}' and '{destination}'.
Use the flight info and search results provided below:

Flight Info:
{flight_info}

Search Results:
{search_results}

Create a structured transportation report strictly covering:
1. Best Option: Balanced, recommended route.
2. Cheapest Option: Lowest cost transit (e.g. buses, sleeper trains).
3. Fastest Option: Quickest route (e.g. direct flight, bullet trains, express taxi).
4. Most Scenic Option: Beautiful sightseeing road/rail trip options (e.g. bike, self-drive, scenic train lines).

Evaluate flights, trains, buses, taxi, self-drive, bike trips, and ferry where applicable. Do not suggest flights for short distances (e.g., under 300 km) where trains or buses are more appropriate. Specify estimated costs in '{currency}', durations, and routes.
"""
    response = llm.invoke([HumanMessage(content=prompt)])
    return {
        "transportation_results": response.content,
        "flight_results": flight_info if flight_info else "Sourced ground transit options.",
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── Hotel Agent ───────────────────────────────────────────────────────────────
def hotel_agent(state: TravelState):
    destination = state.get("destination", "Not specified")
    budget = state.get("budget", "Custom")
    currency = state.get("currency", "USD")
    style = state.get("travel_style", "Solo")
    
    search_query = f"best hotels and stays in {destination} for {style} travel budget {budget} {currency}"
    search_results = tavily_search(search_query)
    
    prompt = f"""You are a Hotel Booking Agent. Recommend actual hotels in '{destination}' matching the travel style '{style}' and budget '{budget} {currency}'.
Use the following search results:
{search_results}

Provide:
- Name and star rating of each hotel (Budget, Mid-range, Luxury categories)
- Highlight why it fits the '{style}' travel style
- Estimated price per night in the correct currency ({currency})
- Never invent hotel names. Suggest actual, real-world hotels.
"""
    response = llm.invoke([HumanMessage(content=prompt)])
    return {
        "hotel_results": response.content,
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── Destination Intelligence Agent ────────────────────────────────────────────
def destination_intelligence_agent(state: TravelState):
    destination = state.get("destination", "Not specified")
    
    if destination == "Not specified":
        return {
            "destination_intelligence": json.dumps({
                "must_try_foods": ["Insufficient verified information found."],
                "street_foods": ["Insufficient verified information found."],
                "restaurants": ["Insufficient verified information found."],
                "cafes": ["Insufficient verified information found."],
                "attractions": ["Insufficient verified information found."],
                "hidden_gems": ["Insufficient verified information found."]
            })
        }
        
    search_query = f"famous local dishes street foods must try restaurants cafes top attractions hidden gems sightseeing in {destination}"
    search_results = tavily_search(search_query)
    
    prompt = f"""You are the Destination Intelligence Agent. Your task is to process real-world search results for '{destination}' and extract structured, verified destination intelligence.

Search Results:
{search_results}

You MUST extract and categorize information into the following exact JSON schema:
{{
  "must_try_foods": ["Actual local dish name 1 - brief description", "Actual local dish name 2 - brief description"],
  "street_foods": ["Actual street food name 1 - brief description", "Actual street food name 2 - brief description"],
  "restaurants": ["Actual restaurant name 1 - brief description & cuisine/price classification", "Actual restaurant name 2 - brief description & cuisine/price classification"],
  "cafes": ["Actual cafe name 1 - brief description", "Actual cafe name 2 - brief description"],
  "attractions": ["Actual attraction name 1 - brief description & significance", "Actual attraction name 2 - brief description & significance"],
  "hidden_gems": ["Actual hidden gem spot 1 - brief description", "Actual hidden gem spot 2 - brief description"]
}}

CRITICAL RULES:
1. Never return generic categories or placeholder phrases like:
   - "Traditional Local Cuisine"
   - "Historic Monuments"
   - "Popular Attractions"
   - "Local Delicacies"
2. Always return actual, real-world names of dishes, restaurants, cafes, attractions, and hidden gems.
3. If no information is found for a category, populate it with a single item: "Insufficient verified information found."
4. Ensure the output is a valid JSON block only. Respond ONLY with the raw JSON enclosed in ```json and ``` blocks.
"""
    response = llm.invoke([
        SystemMessage(content="You are a precise travel data extractor. Respond ONLY with a valid JSON block."),
        HumanMessage(content=prompt)
    ])
    
    content = response.content.strip()
    json_str = ""
    try:
        match = re.search(r'```(?:json)?\s*(.*?)\s*```', content, re.DOTALL | re.IGNORECASE)
        if match:
            json_str = match.group(1).strip()
        else:
            json_str = content
            
        start_idx = json_str.find('{')
        end_idx = json_str.rfind('}')
        if start_idx != -1 and end_idx != -1:
            json_str = json_str[start_idx:end_idx+1]
            
        parsed_data = json.loads(json_str)
        required_keys = ["must_try_foods", "street_foods", "restaurants", "cafes", "attractions", "hidden_gems"]
        for key in required_keys:
            if key not in parsed_data:
                parsed_data[key] = ["Insufficient verified information found."]
        json_str = json.dumps(parsed_data)
    except Exception as e:
        print(f"Error parsing destination intelligence JSON: {e}")
        json_str = json.dumps({
            "must_try_foods": ["Insufficient verified information found."],
            "street_foods": ["Insufficient verified information found."],
            "restaurants": ["Insufficient verified information found."],
            "cafes": ["Insufficient verified information found."],
            "attractions": ["Insufficient verified information found."],
            "hidden_gems": ["Insufficient verified information found."]
        })
        
    return {
        "destination_intelligence": json_str,
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── Itinerary Synthesis Agent (Planner) ───────────────────────────────────────
def itinerary_agent(state: TravelState):
    destination = state.get("destination", "Not specified")
    duration = state.get("duration", "7 Days")
    style = state.get("travel_style", "Solo")
    budget = state.get("budget", "Custom")
    currency = state.get("currency", "USD")
    
    transport = state.get("transportation_results", "")
    hotels = state.get("hotel_results", "")
    
    # Parse destination intelligence
    dest_intel_raw = state.get("destination_intelligence", "{}")
    try:
        dest_intel = json.loads(dest_intel_raw)
    except Exception:
        dest_intel = {}
        
    must_try_foods = ", ".join(dest_intel.get("must_try_foods", []))
    street_foods = ", ".join(dest_intel.get("street_foods", []))
    restaurants = "; ".join(dest_intel.get("restaurants", []))
    cafes = "; ".join(dest_intel.get("cafes", []))
    attractions = "; ".join(dest_intel.get("attractions", []))
    hidden_gems = "; ".join(dest_intel.get("hidden_gems", []))
    
    prompt = f"""You are the Planner Agent. Your job is to create a day-by-day travel plan for a {duration} trip to '{destination}' (travel style: '{style}', budget: '{budget} {currency}').

You MUST build the itinerary directly using the structured destination intelligence below:
- **Accommodations (Hotel base)**: Use these options: {hotels[:1000]}
- **Transportation Sourced**: {transport[:1000]}
- **Sourced Sightseeing Attractions**: Use these real places: {attractions}
- **Sourced Hidden Gems**: Integrate these offbeat spots: {hidden_gems}
- **Sourced Cafes (Breakfast/Leisure)**: Use these: {cafes}
- **Sourced Dining & Restaurants**: Recommend these specific spots for meals: {restaurants}
- **Sourced Dishes to Try**: Suggest trying these: {must_try_foods} and {street_foods}

Itinerary Structure:
Format every day clearly as:
### Day X: [Day Title]
- **Morning**: [Activities & Breakfast suggestion at a sourced cafe/place]
- **Afternoon**: [Sightseeing attractions & Lunch suggestion at a sourced restaurant]
- **Evening**: [Leisure, Dinner suggestion & local specialties]

Make it highly realistic, allocating sensible travel times between spots. Do not invent any attractions or names.
"""
    response = llm.invoke([HumanMessage(content=prompt)])
    return {
        "itinerary": response.content,
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── Lead Consultant Compilation Agent ──────────────────────────────────────────
def final_agent(state: TravelState):
    destination = state.get("destination", "Not specified")
    budget = state.get("budget", "Custom")
    currency = state.get("currency", "USD")
    style = state.get("travel_style", "Solo")
    
    transport = state.get("transportation_results", "")
    hotels = state.get("hotel_results", "")
    itinerary = state.get("itinerary", "")
    
    # Parse destination intelligence
    dest_intel_raw = state.get("destination_intelligence", "{}")
    try:
        dest_intel = json.loads(dest_intel_raw)
    except Exception:
        dest_intel = {}
        
    must_try = "\n".join([f"- {x}" for x in dest_intel.get("must_try_foods", [])])
    street = "\n".join([f"- {x}" for x in dest_intel.get("street_foods", [])])
    restaurants = "\n".join([f"- {x}" for x in dest_intel.get("restaurants", [])])
    cafes = "\n".join([f"- {x}" for x in dest_intel.get("cafes", [])])
    attractions = "\n".join([f"- {x}" for x in dest_intel.get("attractions", [])])
    hidden_gems = "\n".join([f"- {x}" for x in dest_intel.get("hidden_gems", [])])
    
    prompt = f"""You are the Lead Travel Consultant. Compile the final travel response for the trip to '{destination}' ({style} style, budget: {budget} {currency}).

Create a beautifully organized report with the following EXACT sections:
1. Trip Overview: High level summary of the plan.
2. Transportation Options: Sourced flight/ground/rail routes.
3. Hotels: Selected lodging options.
4. Food Guide (Must-Try Dishes, Restaurants, Cafes).
   - Sourced Specialties & Street Foods:
{must_try}
{street}
   - Sourced Dining spots:
{restaurants}
   - Sourced Cafes:
{cafes}
5. Sightseeing Highlights:
{attractions}
   - Sourced Hidden Gems:
{hidden_gems}
6. Day Wise Plan: Summarized day-by-day routing.
7. Budget Breakdown: Detailed line-item cost estimates formatted strictly in the active currency ({currency}).
8. Travel Tips (packing, local customs, safety).

Use the itinerary details provided:
- Itinerary Details: {itinerary[:2000]}
- Transportation Details: {transport[:1000]}
- Hotel Details: {hotels[:1000]}

Make it extremely professional and polished. Format all prices in '{currency}'.
"""
    response = llm.invoke([HumanMessage(content=prompt)])
    return {
        "messages": [response],
        "llm_calls": state.get("llm_calls", 0) + 1
    }

# ── LangGraph Workflow Configuration ──────────────────────────────────────────
graph = StateGraph(TravelState)

graph.add_node("extraction_agent", extraction_agent)
graph.add_node("transportation_agent", transportation_agent)
graph.add_node("hotel_agent", hotel_agent)
graph.add_node("destination_intelligence_agent", destination_intelligence_agent)
graph.add_node("itinerary_agent", itinerary_agent)
graph.add_node("final_agent", final_agent)

graph.add_edge(START, "extraction_agent")
graph.add_edge("extraction_agent", "transportation_agent")
graph.add_edge("transportation_agent", "hotel_agent")
graph.add_edge("hotel_agent", "destination_intelligence_agent")
graph.add_edge("destination_intelligence_agent", "itinerary_agent")
graph.add_edge("itinerary_agent", "final_agent")
graph.add_edge("final_agent", END)

# Persistent Saver PostgreSQL DB Configuration
_conn = psycopg.connect(DATABASE_URL, autocommit=True)
checkpointer = PostgresSaver(_conn)
checkpointer.setup()

app = graph.compile(checkpointer=checkpointer)

if __name__ == "__main__":
    config = {
        "configurable": {
            "thread_id": "Purvi"
        }
    }

    user_input = input("Enter travel request: ")

    result = app.invoke(
        {
            "messages": [
                HumanMessage(content=user_input)
            ],
            "user_query": user_input,
            "origin_city": "",
            "destination": "",
            "duration": "",
            "budget": "",
            "currency": "",
            "travel_style": "",
            "transportation_results": "",
            "flight_results": "",
            "hotel_results": "",
            "destination_intelligence": "",
            "itinerary": "",
            "llm_calls": 0
        },
        config=config
    )

    print("\n" + "="*50)
    print("FINAL ITINERARY & RESPONSE")
    print("="*50)
    print(result["messages"][-1].content)
