# Unit Economics & Commercial Pricing Model (`S5.6`)

> **Cost Source:** Derived directly from `backend/app/observability/cost_ledger.py` (`DEFAULT_STAGE_PRICING_INR`, FX baseline `1 USD = ₹85.0`) and `docs/adr/ADR-002-data-residency.md`.

## 1. Per-Claim Variable COGS Breakdown
Representative motor claim profile:
- `90` seconds STT audio (`gnani-prisma-v3`)
- `2,500` LLM slot-extraction tokens (`gemini-flash-lite-latest` in `standard` mode vs self-hosted Qwen/Gemma on Indian GPU in `india_only` mode)
- `450` TTS characters (`gnani-timbre-v2.5`)
- `4` asynchronous evidence images (`vision_worker`, BSD-3-Clause Faster R-CNN + MobileNetV3-Small)
- `15 MB` (`15,360 KB`) 1-year WORM S3 originals + derived storage (`ap-south-1`)
- `1` WhatsApp live-capture utility template message (`sms_whatsapp`)
- Optional `1` DigiLocker RC/DL consent-first pull (`digilocker`)

| Cost Line Item | Units | `standard` Mode (₹) | `india_only` Mode (₹) |
|---|---:|---:|---:|
| STT (`gnani-prisma-v3`, `₹0.017/sec`) | `90 s` | `₹1.5300` | `₹1.5300` |
| LLM Slot Extraction | `2,500 tok` | `₹0.0525` | `₹0.4500` *(amortized Indian GPU)* |
| TTS (`gnani-timbre-v2.5`, `₹0.001275/char`) | `450 char` | `₹0.5738` | `₹0.5738` |
| Vision Worker (`₹0.2125/job` × 4 photos) | `4 jobs` | `₹0.8500` | `₹0.8500` |
| WORM S3 Storage (`ap-south-1`, `₹0.000002/KB` × 15,360 KB) | `15 MB` | `₹0.0307` | `₹0.0307` |
| WhatsApp Capture Handoff | `1 msg` | `₹0.5500` | `₹0.5500` |
| **Subtotal (Without DigiLocker)** | - | **`₹3.59`** | **`₹3.98`** |
| Optional DigiLocker RC/DL Pull | `1 pull` | `₹1.5000` | `₹1.5000` |
| **Total Variable COGS (With DigiLocker)** | - | **`₹5.09`** | **`₹5.48`** |

## 2. Monthly Infrastructure Amortization (1k / 10k / 50k Claims)
| Monthly Volume | Fixed Infra (DB/API/Observability, `ap-south-1`) | Infra / Claim (₹) | Total COGS / Claim `standard` (₹) | Total COGS / Claim `india_only` (₹) |
|---:|---:|---:|---:|---:|
| `1,000` claims/mo | `₹25,000` | `₹25.00` | `₹30.09` | `₹30.48` |
| `10,000` claims/mo | `₹65,000` | `₹6.50` | `₹11.59` | `₹11.98` |
| `50,000` claims/mo | `₹1,80,000` | `₹3.60` | `₹8.69` | `₹9.08` |

## 3. Commercial Pricing Tiers & Gross Unit Margin
| Commercial Plan | Target Buyer | List Price (INR) | Gross Margin @ 1k/mo (`india_only`) | Gross Margin @ 10k/mo (`india_only`) |
|---|---|---:|---:|---:|
| **Pilot-for-Data-Rights** | Garages / Surveyors (`G0-6` MOU) | `₹49 / claim file` *(or ₹0 SaaS fee w/ consented invoice rights)* | `37.8%` *(paid pilot)* | `75.6%` |
| **Per Claim File (B2B Standard)** | Garages, Fleets, Agents (`/workspace`) | `₹129 / claim file` | **`76.4%`** | **`90.7%`** |
| **Per Verified Photo Set** | High-volume inspection desks | `₹79 / 4-photo verified set` | **`61.4%`** | **`84.8%`** |
| **Per Filer Seat (Monthly)** | Repeat filer shops (up to 40 claims/seat) | `₹2,999 / seat / month` | **`59.3%`** | **`84.0%`** |
| **Enterprise Insurer Decision Support** | `< ₹50,000` own-damage motor desks | `₹99 / claim + SLA` *(10k+/mo tier)* | - | **`87.9%`** |

> **Margin Conclusion:** Every commercial tier produces a **positive gross unit margin** from pilot scale (`1,000` claims/mo) upward in both `standard` and `india_only` hosting modes.
