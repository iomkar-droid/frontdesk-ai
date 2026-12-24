"""Generates sample_data/market/market.json: ~45 FAKE companies across industries (stand-in for a country business database)."""
import json
import random
from pathlib import Path

random.seed(7)
CITIES = [("Belagavi","India"),("Pune","India"),("Mumbai","India"),("Bengaluru","India"),("Hubballi","India"),("Chennai","India"),("Delhi","India"),("Austin","USA")]
# industry: (name words, description of what they do, has, lacks)
SPEC = {
 "Dental & Healthcare Clinics": (["Smile","Care","Dental","Oral","Pearl"], "is a dental clinic offering general dentistry, braces and teeth cleaning",
    ["braces","teeth cleaning"], ["online booking","appointment reminders","emergency dental care"]),
 "Software & SaaS": (["Cloud","Data","Byte","Nimbus","Logic"], "is a software company selling business applications and helpdesk software to customers",
    ["ticketing system","public api"], ["ai chatbot","analytics dashboard"]),
 "Logistics & Freight": (["Swift","Road","Cargo","Link","Move"], "is a road freight and logistics company with a regional truck fleet",
    ["road freight","warehousing"], ["real-time tracking","cold chain transport","customer portal"]),
 "Retail & E-commerce": (["Bazaar","Kart","Shop","Mart","Basket"], "is an online and offline retailer selling consumer products and handling customer support tickets",
    ["online store"], ["helpdesk software","ai chatbot","last-mile delivery"]),
 "Restaurants & Food Service": (["Spice","Tandoor","Fresh","Feast","Grill"], "is a restaurant group serving fresh food and sourcing frozen and dairy ingredients",
    ["dine-in"], ["cold chain transport","online ordering","customer support"]),
 "Manufacturing": (["Forge","Steel","Mech","Prime","Alloy"], "is a manufacturer shipping industrial goods to dealers across the country",
    ["factory production"], ["freight partner","real-time tracking","warehousing"]),
 "Schools & Education": (["Vidya","Bright","Scholar","Gyan","Nalanda"], "is a private school with several hundred students and a busy admissions office",
    ["classroom teaching"], ["school dental checkups","helpdesk software","ai chatbot"]),
 "Corporate Offices": (["Apex","Zenith","Orbit","Vertex","Summit"], "is a services company with a large office workforce",
    ["it services"], ["corporate dental camps","helpdesk software","employee wellness"]),
 "Diagnostic Labs & Pharmacies": (["Medi","Path","Cure","Lab","Pharma"], "is a diagnostics lab and pharmacy chain handling medicines and samples",
    ["blood tests"], ["online booking","cold chain transport","customer portal"]),
}
SUFFIXES = ["Works", "Point", "Hub", "Group", "Plus", "Co"]
rows = []
for industry, (words, base, has, lacks) in SPEC.items():
    for i in range(5):
        city, country = random.choice(CITIES)
        name = f"{random.choice(words)}{random.choice(SUFFIXES)} {industry.split()[0][:6]}".strip()
        chosen = random.sample(lacks, random.randint(1, len(lacks)))
        unverified = i == 4          # last one per industry: the lack is listed in the data but NOT stated in its text -> must show "unverified"
        desc = f"{name} {base} in {city}."
        if not unverified:
            desc += "".join(f" It does not yet offer {lack}." for lack in chosen)
        desc += f" It currently provides {', '.join(has)}."
        rows.append({"id": f"{industry[:3].upper()}-{len(rows):03d}", "name": name,
                     "website": f"https://www.{name.lower().replace(' ', '')}.example.com", "industry": industry, "city": city,
                     "country": country, "size": random.choice(["small", "medium", "large"]), "description": desc, "has": has, "lacks": chosen})
out = Path(__file__).parent / "market" / "market.json"
out.parent.mkdir(exist_ok=True)
out.write_text(json.dumps(rows, indent=1))
print(len(rows), "fake companies written")
