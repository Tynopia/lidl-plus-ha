# Lidl Plus for Home Assistant

[![Open in Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Tynopia&repository=lidl-plus-ha&category=integration)

[Lidl Plus](https://www.lidl.de/c/lidl-plus/s10007388) is the loyalty app of the supermarket chain Lidl. This integration brings your account to Home Assistant: points, coupons, offers, digital receipts, spending and the shopping list, which syncs both ways.

> [!WARNING]
> This is an unofficial project without any connection to Lidl. Lidl offers no public API. The integration talks to the same servers as the Android app, which can change or refuse access at any time. Lidl could also object to using your account this way. Use it at your own risk.

## What you get

| Feature | What it does |
|---|---|
| **Points** | Balance, expiring points and their date, redeemable rewards |
| **Spending** | Today, this month and this year, from your digital receipts |
| **History** | Long-term statistic *Lidl Plus spending* with every receipt at its real time of purchase, including those from before the installation |
| **Receipts** | Last receipt with total, savings, store and articles |
| **Coupons** | A to-do list: tick a coupon to activate it. A button activates all of them |
| **Offers** | Number of current offers in your store, details through an action |
| **Shopping lists** | One to-do list per list in the app. `2 x Milk` sets the quantity, the description is the comment |
| **Account** | Card number, name and upcoming points (disabled by default) |

For example, you can:

- see what you spend per month, also for the time before you installed the integration
- add groceries by voice and find them in the app at the store
- activate all coupons every week without opening the app
- get a message before points expire

### How often data is updated

| Data | Interval |
|---|---|
| Points and receipts | 1 hour |
| Coupons, offers, rewards and account | 6 hours |
| Shopping lists | 5 minutes, adjustable |

Changes you make in Home Assistant are sent at once. If Lidl refuses requests, the integration waits an hour.

## Installation

Requires Home Assistant 2026.12 or later.

1. Go to **Settings → Marketplace**, search for *Lidl Plus* and install it. The button at the top of this page opens it directly.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Lidl Plus**.

### Setup

| Field | Meaning |
|---|---|
| **Country** | The country that is set in the Lidl Plus app. To change it later, remove the integration and add it again |
| **Language** | The language of the sign-in page and of texts from Lidl. Only asked if Lidl offers several in your country |
| **Callback address** | The address Lidl answers with after you sign in, see below |


You sign in on Lidl's own website, so Home Assistant never sees your password. Lidl then answers with an address that only the phone app can open (`com.lidlplus.app://callback?…`). You copy that address from the developer tools of your browser; the setup dialog explains each step. Use a computer, because on a phone the app would take the address.

When the sign-in expires, Home Assistant asks you to sign in again with the same account.

### Options

Go to **Settings → Devices & services → Lidl Plus** and open the options of the entry.

| Option | Meaning |
|---|---|
| **Store** | Used for offers, coupons and rewards. Leave it empty to use the store of your last receipt. Choose one if you have no digital receipt yet: Lidl shows many coupons only for your store |
| **Shopping list interval** | How often changes from the app are fetched, from 1 to 60 minutes. The default is 5 |

### Removal

1. Go to **Settings → Devices & services → Lidl Plus**.
2. Open the menu of the entry and select **Delete**.
3. Remove *Lidl Plus* in the Marketplace and restart Home Assistant.
4. Optional: delete the statistic *Lidl Plus spending* in **Developer tools → Statistics**.

## Spending as a chart

Add a **Statistics graph** card and choose the statistic *Lidl Plus spending*:

```yaml
type: statistics-graph
title: Lidl spending
entities:
  - lidl_plus:spending_de_xxxxxxxx # yours is in Developer tools → Statistics
stat_types: [change]
period: month
chart_type: bar
days_to_show: 365
```

## Actions

Only `add_product` changes something: it puts a product on a shopping list. The others just return data.

| Action | Field | Required | Meaning |
|---|---|---|---|
| all except `add_product` | `config_entry_id` | yes | The account to use |
| `lidl_plus.get_receipts` | `start_date` | no | First day |
| | `end_date` | no | Last day, included |
| `lidl_plus.get_receipt` | `receipt_id` | yes | The `id` from `get_receipts` |
| `lidl_plus.get_offers` | | | |
| `lidl_plus.search_products` | `query` | yes | Text to search for in your store |
| `lidl_plus.add_product` | `entity_id` (target) | yes | The shopping list |
| | `product_id` | yes | The `id` from `search_products` |
| | `quantity` | no | 1 to 99, the default is 1 |

```yaml
action: lidl_plus.get_receipts
data:
  config_entry_id: YOUR_ENTRY
  start_date: "2026-12-01"
response_variable: december
```

`search_products` returns the title, brand, packaging and image of each product. If Lidl provides them, it also returns the price, old price, discount, deposit and Lidl Plus price. A product that is already on the list gets a higher quantity, like in the app. This script adds the first match:

```yaml
sequence:
  - action: lidl_plus.search_products
    data:
      config_entry_id: YOUR_ENTRY
      query: milk
    response_variable: found
  - condition: template
    value_template: "{{ found.products | count > 0 }}"
  - action: lidl_plus.add_product
    target:
      entity_id: todo.lidl_plus_shopping_list
    data:
      product_id: "{{ found.products[0].id }}"
      quantity: 2
```

## Automation examples

The entity IDs can be different in your installation.

```yaml
alias: Tell me about a new receipt
triggers:
  - trigger: state
    entity_id: sensor.lidl_plus_last_purchase
    not_from: [unavailable, unknown]
    not_to: [unavailable, unknown]
actions:
  - action: notify.send_message
    target:
      entity_id: notify.my_phone
    data:
      message: "Lidl: {{ states('sensor.lidl_plus_last_receipt', with_unit=True) }}"
```

```yaml
alias: Activate all coupons on Monday
triggers:
  - trigger: time
    at: "07:00:00"
    weekday: mon
actions:
  - action: button.press
    target:
      entity_id: button.lidl_plus_activate_all_coupons
```

## Known limitations

- Lidl sends some receipts as separate articles and others as a printed page. For a printed page, `get_receipt` returns the plain `text` and `items` stays empty.
- Receipts you delete in the app still count as spending.
- *Activate all coupons* skips coupons that need a choice of articles, are locked, or are for other stores or the online shop.
- Items you add in the to-do list of Home Assistant are free text, like text you type in the app. Use the actions to add a product. Products you choose in the app stay linked to Lidl's catalog, unless you rename them in Home Assistant.
- Rewards are only shown. The integration never spends points.
- Not every country has every feature. Digital receipts, for example, are missing in Latvia.
- In Bulgaria and Croatia, purchases from before the euro are counted as if they were in euros.
- Points have no history from before the installation, because Lidl only provides the current balance.

## Troubleshooting

<details>
<summary>"This is not the address of this sign-in"</summary>

The address must start with `com.lidlplus.app://callback` and contain `code` and `state`. An address with `connect/authorize/callback` is the wrong one. In Firefox, select that request in the Network tab and copy the value of **Location** under **Response Headers**. It must also come from the link in the dialog that is open now, not from an earlier one.
</details>

<details>
<summary>"Lidl refused the code"</summary>

The code works only once and only for a short time. Sign in again with the new link in the dialog and paste the address right away.
</details>

<details>
<summary>Some values are unknown</summary>

Lidl does not offer every feature in every country. Offers and rewards also need a store: choose one in the options if you have no digital receipt yet. The log names the parts Lidl gave no usable answer for.
</details>

<details>
<summary>All entities are unavailable</summary>

Lidl cannot be reached or refuses requests. The integration tries again on its own. If this lasts for more than a day, [open an issue](https://github.com/Tynopia/lidl-plus-ha/issues) and attach the diagnostics.
</details>

## Privacy

The integration talks only to Lidl. Home Assistant stores the sign-in token and the list of receipts (date, total, savings, number of articles) locally and deletes both when you remove the integration. The spending statistic stays until you delete it in Developer tools. Diagnostics contain only settings and counts.

## Development

The API was read from the official Android app 17.14.25.

```sh
pip install -r requirements_test.txt
ruff check . && ruff format --check .
mypy --strict custom_components/lidl_plus
pytest --cov=custom_components.lidl_plus --cov-fail-under=95
```

[MIT licence](LICENSE)
