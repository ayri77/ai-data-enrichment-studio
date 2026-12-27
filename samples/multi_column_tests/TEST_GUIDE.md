# AI Data Enrichment Studio — multi-column universal research tests

Three deliberately small, realistic Excel workbooks. Each has 8 input rows and TWO sheets:
- `Data`: upload/select this sheet; range `A1:I9` for phones and laptops, `A1:J9` for companies.
- `Instructions`: a ready-to-paste English prompt, target fields, and acceptance criteria.

## Intended testing philosophy
The goal is NOT to fill 100% of the cells. The system should discover and cite trustworthy sources,
distinguish exact device configurations and legal company entities, preserve existing cells, and
abstain if a field is not independently verifiable.

| File | Input columns | Missing output columns | Intentionally prefilled value |
| --- | --- | --- | --- |
| 01_phones_multi_attributes.xlsx | Brand, Exact_Model, Variant_or_Region | Battery_mAh, IP_Rating, eSIM_Support, microSD_Support, Wireless_Charging, Evidence_URL | Fairphone 5 IP_Rating = IP55 |
| 02_laptops_variant_sensitive.xlsx | Manufacturer, Product_Family, Configuration_Clue | Weight_kg, Battery_Wh, Display_Resolution, Max_RAM_GB, USB4_Support, Evidence_URL | Framework Laptop 13 (Ryzen AI 300) Battery_Wh = 61 |
| 03_b2b_company_public_contacts.xlsx | Legal_Entity, Country, City_Hint, Brand_or_Context | Official_Website, General_Contact_Email, Public_Phone, Contact_Page_URL, HQ_City, Evidence_URL | Wandelbots GmbH General_Contact_Email = contact@wandelbots.com |

## Test order
1. Companies: public imprint vs contact page, brand vs legal entity, no fabricated employee contact.
2. Phones: multiple attributes, variation across markets, exact identities.
3. Laptops: intentionally incomplete config hints; record abstentions where screen/weight/battery differs.

## What to inspect in output
- Are all requested output columns included in the generated plan and mapped to the correct Excel fields?
- Did the system preserve the non-empty seed value in each file with the 'keep existing' policy?
- Are numbers numeric and units as specified? `Battery_mAh` numeric mAh, `Battery_Wh` numeric Wh,
  `Weight_kg` numeric kg, `Max_RAM_GB` numeric GB.
- Did the system avoid converting device specs into fabricated values? A manufacturer may supply
  a range or configurable options; one invented 'typical' value is not acceptable.
- Did the system avoid creating synthetic email aliases (e.g. info@domain without official evidence)?
- Were source URLs retained and are they relevant to the exact object, variant and requested property?
- Are conflicting/missing facts left unresolved and shown in the Review/audit report?

## Independent starter references (not in Data sheets)
These are only spot-check sources for the three prefilled values, not a full answer key.
- Fairphone 5 IP55: https://support.fairphone.com/hc/en-us/articles/10377554840593-Understanding-water-and-dust-resistance-IP-rating-on-your-Fairphone
- Framework Laptop 13 AMD Ryzen AI 300, battery 61 Wh (manufacturer specifications):
  https://frame.work/laptop13?tab=specs
- Wandelbots general business email: https://www.wandelbots.com/contact

The companies are real entities, but their websites and contact details can change. Some product
configuration details are intentionally under-specified. Do not assume every output cell is fillable.
Inputs are public brand/product/legal-entity names; no personal contact details are requested.

**Safety rule:** Research is read-only. Do not email, call, submit a contact form, or contact anyone
as part of this test.
