# Gestion Velora Reply Playbook

These are draft components, not send-ready promises. Keep replies short, match the thread's
language, use the existing Outlook signature, and remove bracketed reviewer prompts.

## 1. Tenant onboarding — French

**Trigger:** new tenant, lease start, system registration.

> Bonjour [Nom],
>
> Bien reçu. Afin d'ajouter le nouveau locataire à l'intercom, à UpperBee et à
> l'Expedibox, il nous faut [documents manquants: copie du bail / assurance locataire /
> règlements signés / coordonnées].
>
> Une fois les documents reçus, nous confirmerons l'activation des accès.
>
> Merci.

## 2. Tenant onboarding — English

> Hi [Name],
>
> Well received. To add the new tenant to the intercom, UpperBee, and Expedibox,
> we still need [missing documents].
>
> Once received, we will confirm that access has been activated.
>
> Thanks.

## 3. Intercom/Expedibox activation

> Bonjour [Nom],
>
> Bien reçu. [Nom du résident] a été ajouté à l'intercom et à l'Expedibox pour
> l'unité [unité]. Pour ouvrir la porte lors d'un appel de l'intercom, composez le 9.
>
> Merci.

> Hi [Name],
>
> Well received. [Resident] has been added to the intercom and Expedibox for unit
> [unit]. When the intercom calls, press 9 to open the door.
>
> Thanks.

## 4. Fob or garage remote — payment required

> Bonjour [Nom],
>
> Un [fob / contrôleur de garage] coûte [montant confirmé]. Nous pouvons vous envoyer
> une facture Square pour le paiement. Une fois le paiement reçu, [modalité de remise].
>
> Merci.

Reviewer gate: verify the current price, tax, authority to issue, inventory, and delivery method.

## 5. Private-unit responsibility

> Hi [Name],
>
> Based on the information provided, this appears to be within the private unit and
> normally falls under the co-owner's responsibility. Please contact the unit owner to
> arrange the work. If you can send [photo/document/detail], we can confirm whether any
> common element is involved.
>
> Thanks.

Reviewer gate: do not assert responsibility when the declaration, location, or cause is unclear.

## 6. Maintenance acknowledgement

> Bonjour [Nom],
>
> Bien reçu. Nous allons [demander une soumission / communiquer avec l'entrepreneur /
> vérifier la responsabilité]. Pouvez-vous nous transmettre [photos, unité, disponibilité,
> urgence, accès requis]?
>
> Nous vous ferons un suivi au plus tard [date approuvée].
>
> Merci.

## 7. Contractor follow-up

> Bonjour [Nom],
>
> Auriez-vous un suivi concernant [travaux/soumission]? Merci de confirmer [prix, portée,
> date de début, durée, accès requis et garantie].
>
> Merci.

## 8. Non-budgeted expense / board approval

> Hi [Board/Name],
>
> The proposed expense is [amount] plus taxes and is not included in the approved budget.
> I recommend obtaining the board's direction before authorizing the work. [Options and
> operational impact].
>
> Please confirm how you would like us to proceed.
>
> Thanks.

## 9. Notary or sale documents

> Bonjour [Nom],
>
> Bien reçu. Pour traiter la demande concernant l'unité [unité], veuillez confirmer
> [documents demandés, période de l'état de compte, date de vente et coordonnées du notaire].
> Nous transmettrons uniquement les documents autorisés et disponibles au dossier.
>
> Merci.

Reviewer gate: confirm authority, applicable fee, current document versions, and privacy scope.

## 10. Invoice issued

> Bonjour [Nom],
>
> La facture [numéro] de [montant] vous a été transmise via Square. Elle concerne
> [objet] et est payable au plus tard le [échéance].
>
> Merci.

Workflow: apply `Invoices + Unpaid + Task Created`.

## 11. Payment confirmed

> Bonjour [Nom],
>
> Nous confirmons la réception du paiement de [montant] pour la facture [numéro].
> [Prochaine étape vérifiée, s'il y a lieu.]
>
> Merci.

Workflow: only after reconciliation; replace `Unpaid/Overdue` with `Paid + Done`.

## 12. Payment mismatch or failed deposit

> Bonjour [Nom],
>
> Nous avons reçu un avis indiquant que [paiement/dépôt] n'a pas pu être traité en raison
> de [raison confirmée]. Nous vérifions actuellement [compte/information] et vous ferons un
> suivi dès que la situation est corrigée.
>
> Merci.

Reviewer gate: never include complete banking details or an unverified cause.

## 13. Clarification before action

> Hi [Name],
>
> To make sure we handle this correctly, could you confirm [single concrete question]?
>
> Thanks.

## 14. Waiting follow-up

> Bonjour [Nom],
>
> Petit suivi concernant [objet]. Pouvez-vous confirmer [élément attendu] et nous indiquer
> quand nous pouvons prévoir [soumission/intervention/document]?
>
> Merci.

## Template improvement loop

For every approved draft, record the template used and the operator's edits. Propose a template
change only after at least three similar edits. Never learn access codes, bank details, identity
documents, prices, dates, or legal conclusions as reusable fixed text.
