# Five example trades

Use these to learn how a trade earns money, to train someone new, and to check the first real trade against.

**What is real and what is not.** The purchase prices lie inside price levels published in December 2026 or the source named. The companies are invented. The buyer's prices are assumptions. Freight and all other costs are the app's own estimates with its built-in settings: get a real quote before you promise a price. Import duty is paid by the buyer and is not in these tables.

Exchange rate used: 92.4 rupees per US dollar. This page is written by `scripts/example_trades.py`; do not change it by hand.

| Trade | Buyer pays (USD) | Left for PortLess (USD) | Margin |
|---|---:|---:|---:|
| Basmati rice to the Emirates | 71,000 | 6,070 | 8.5 % |
| Turmeric to Germany, bought at the supplier's gate | 48,960 | 6,336 | 12.9 % |
| Frozen shrimp to Japan | 194,400 | 16,877 | 8.7 % |
| Groundnuts to Vietnam from two suppliers | 152,000 | 13,154 | 8.7 % |
| Psyllium husk to the United States, a little less loaded than ordered | 193,600 | 16,193 | 8.4 % |

## 1. Basmati rice to the Emirates

The plain case: one supplier, heavy goods, a short sea trip.

- **Goods:** 50 MT 1121 basmati rice, steam (HS 100630), sold CIF Jebel Ali
- **Supplier:** Example Rice Mills, Karnal, Haryana 132001: 50 MT at USD 1,200.00 per MT FOB
- **Price level found:** 1,170 to 1,260 USD/MT FOB Mundra for 1121 steam, November and December 2026
- **Containers:** 2 × 20DRY, 100 % full

| What | USD per MT | USD in all |
|---|---:|---:|
| Buyer pays | 1,420.00 | 71,000 |
| Supplier gets | 1,200.00 | 60,000 |
| Export customs agent (CHA) and shipping bill | 3.00 | 150 |
| Export documents and certificates (origin, phytosanitary) | 2.40 | 120 |
| Ocean freight to AE | 45.00 | 2,250 |
| Independent pre-shipment inspection and loading supervision | 12.00 | 600 |
| Exchange-rate buffer (supplier paid in INR) | 7.10 | 355 |
| Marine cargo insurance (CIF, to the named port / place) | 7.81 | 390 |
| Escrow provider fee | 14.20 | 710 |
| Contingency (demurrage, FX moves, small surprises) | 7.10 | 355 |
| **Left for PortLess** | **121.39** | **6,070** (8.5 %) |

The lowest price that still leaves 8 % is USD 1,411.29 per MT. The buyer first offered USD 1,340, which leaves 3.2 %: too low, so PortLess asks for more. Agreed: USD 1,420.

USD 710 of the costs are only kept aside for surprises. If nothing goes wrong, the profit is USD 6,780.

Money leaves the escrow in four steps: USD 21,300 when the order is placed with the supplier, USD 28,400 when the inspection is passed, USD 14,200 when the goods are exported, USD 7,100 when the buyer accepts the goods.

## 2. Turmeric to Germany, bought at the supplier's gate

The supplier quotes in rupees and ex works, so the truck to the port and the port handling are our cost.

- **Goods:** 18 MT Turmeric fingers, double polished (HS 091030), sold CIF Hamburg
- **Supplier:** Example Spices, Erode, Tamil Nadu 638001: 18 MT at USD 2,121.21 (INR 196,000) per MT EXW
- **Price level found:** about 2,290 to 2,410 USD/MT FOB for polished fingers, late December 2026; ex works is a little lower
- **Containers:** 1 × 20DRY, 98.2 % full

| What | USD per MT | USD in all |
|---|---:|---:|
| Buyer pays | 2,720.00 | 48,960 |
| Supplier gets | 2,121.21 | 38,182 |
| Inland transport, supplier to port | 12.18 | 219 |
| Origin terminal handling and container stuffing | 10.00 | 180 |
| Export customs agent (CHA) and shipping bill | 8.33 | 150 |
| Export documents and certificates (origin, phytosanitary) | 6.67 | 120 |
| Ocean freight to DE | 105.56 | 1,900 |
| Independent pre-shipment inspection and loading supervision | 33.33 | 600 |
| Exchange-rate buffer (supplier paid in INR) | 13.60 | 245 |
| Inland transit insurance, supplier's warehouse to port | 1.36 | 24 |
| Marine cargo insurance (CIF, to the named port / place) | 14.96 | 269 |
| Escrow provider fee | 27.20 | 490 |
| Contingency (demurrage, FX moves, small surprises) | 13.60 | 245 |
| **Left for PortLess** | **352.00** | **6,336** (12.9 %) |

The lowest price that still leaves 8 % is USD 2,569.66 per MT. The buyer first offered USD 2,750, which leaves 13.9 %: enough. Agreed: USD 2,720.

USD 490 of the costs are only kept aside for surprises. If nothing goes wrong, the profit is USD 6,826.

Money leaves the escrow in four steps: USD 14,688 when the order is placed with the supplier, USD 19,584 when the inspection is passed, USD 9,792 when the goods are exported, USD 4,896 when the buyer accepts the goods.

## 3. Frozen shrimp to Japan

Refrigerated boxes cost more, and the buyer's first price is refused.

- **Goods:** 24 MT Frozen vannamei shrimp (HS 030617), sold CIF Yokohama
- **Supplier:** Example Seafoods, Kakinada, Andhra Pradesh 533001: 24 MT at USD 7,050.00 per MT FOB
- **Price level found:** 7.03 USD/kg average for India's vannamei exports in 2025-26
- **Containers:** 1 × 40RH, 92.3 % full

| What | USD per MT | USD in all |
|---|---:|---:|
| Buyer pays | 8,100.00 | 194,400 |
| Supplier gets | 7,050.00 | 169,200 |
| Export customs agent (CHA) and shipping bill | 6.25 | 150 |
| Export documents and certificates (origin, phytosanitary) | 5.00 | 120 |
| Ocean freight to JP | 104.00 | 2,496 |
| Independent pre-shipment inspection and loading supervision | 25.00 | 600 |
| Exchange-rate buffer (supplier paid in INR) | 40.50 | 972 |
| Marine cargo insurance (CIF, to the named port / place) | 44.55 | 1,069 |
| Escrow provider fee | 81.00 | 1,944 |
| Contingency (demurrage, FX moves, small surprises) | 40.50 | 972 |
| **Left for PortLess** | **703.20** | **16,877** (8.7 %) |

The lowest price that still leaves 8 % is USD 8,038.29 per MT. The buyer first offered USD 7,500, which leaves 1.6 %: too low, so PortLess asks for more. Agreed: USD 8,100.

USD 1,944 of the costs are only kept aside for surprises. If nothing goes wrong, the profit is USD 18,821.

Money leaves the escrow in four steps: USD 58,320 when the order is placed with the supplier, USD 77,760 when the inspection is passed, USD 38,880 when the goods are exported, USD 19,440 when the buyer accepts the goods.

## 4. Groundnuts to Vietnam from two suppliers

One buyer wants more than one supplier can give. Each supplier has its own price, containers, inspection and payments.

- **Goods:** 100 MT Groundnut kernels, bold 40/50 (HS 120242), sold CIF Cat Lai
- **Supplier:** Example Agro One, Rajkot, Gujarat 360001: 60 MT at USD 1,270.00 per MT FOB
- **Supplier:** Example Agro Two, Jamnagar, Gujarat 361001: 40 MT at USD 1,295.00 per MT FOB
- **Price level found:** 1,245 to 1,300 USD/MT FOB for bold grades, 23 November 2026
- **Containers (Example Agro One):** 3 × 20DRY, 80 % full
- **Containers (Example Agro Two):** 2 × 20DRY, 80 % full

| What | USD per MT | USD in all |
|---|---:|---:|
| Buyer pays | 1,520.00 | 152,000 |
| Supplier gets | 1,280.00 | 128,000 |
| Export customs agent (CHA) and shipping bill | 1.50 | 150 |
| Export documents and certificates (origin, phytosanitary) | 1.20 | 120 |
| Ocean freight to VN | 55.00 | 5,500 |
| Independent pre-shipment inspection and loading supervision | 12.00 | 1,200 |
| Exchange-rate buffer (supplier paid in INR) | 7.60 | 760 |
| Marine cargo insurance (CIF, to the named port / place) | 8.36 | 836 |
| Escrow provider fee | 15.20 | 1,520 |
| Contingency (demurrage, FX moves, small surprises) | 7.60 | 760 |
| **Left for PortLess** | **131.54** | **13,154** (8.7 %) |

The lowest price that still leaves 8 % is USD 1,508.89 per MT. The buyer first offered USD 1,480, which leaves 6.3 %: too low, so PortLess asks for more. Agreed: USD 1,520.

USD 1,520 of the costs are only kept aside for surprises. If nothing goes wrong, the profit is USD 14,674.

Money leaves the escrow in four steps: USD 45,600 when the order is placed with the supplier, USD 60,800 when the inspection is passed, USD 30,400 when the goods are exported, USD 15,200 when the buyer accepts the goods.

## 5. Psyllium husk to the United States, a little less loaded than ordered

Light goods fill the box before they reach its weight, so each tonne carries more freight. The inspector counts 400 kg too little, and the buyer gets that money back.

- **Goods:** 22 MT Psyllium husk 98 % (HS 121190), sold CIF New York
- **Supplier:** Example Husk Mill, Siddhpur, Gujarat 384151: 22 MT at USD 7,600.00 per MT FOB
- **Price level found:** 7,400 to 7,900 USD/MT FOB Mundra for 98 % husk, 31 December 2026; 22 MT in a 40' high cube
- **Containers:** 1 × 40HC, 98.4 % full

| What | USD per MT | USD in all |
|---|---:|---:|
| Buyer pays | 8,800.00 | 193,600 |
| Supplier gets | 7,600.00 | 167,200 |
| Export customs agent (CHA) and shipping bill | 6.82 | 150 |
| Export documents and certificates (origin, phytosanitary) | 5.45 | 120 |
| Ocean freight to US | 200.00 | 4,400 |
| Independent pre-shipment inspection and loading supervision | 27.27 | 600 |
| Exchange-rate buffer (supplier paid in INR) | 44.00 | 968 |
| Marine cargo insurance (CIF, to the named port / place) | 48.40 | 1,065 |
| Escrow provider fee | 88.00 | 1,936 |
| Contingency (demurrage, FX moves, small surprises) | 44.00 | 968 |
| **Left for PortLess** | **736.06** | **16,193** (8.4 %) |

The lowest price that still leaves 8 % is USD 8,764.16 per MT. The buyer first offered USD 8,700, which leaves 7.3 %: too low, so PortLess asks for more. Agreed: USD 8,800.

USD 1,936 of the costs are only kept aside for surprises. If nothing goes wrong, the profit is USD 18,129.

Money leaves the escrow in four steps: USD 58,080 when the order is placed with the supplier, USD 77,440 when the inspection is passed, USD 38,720 when the goods are exported, USD 19,360 when the buyer accepts the goods.

Only 21.6 MT are loaded. After a person approves it, the buyer gets USD 3,520 back and the supplier is paid USD 3,040 less. PortLess earns USD 480 less before costs, and the order goes on.
