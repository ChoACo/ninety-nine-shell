"""Automatic repair for workspaces saved with an unassessed condition."""
from core.vision import prepare_condition_images


def assess_pending_conditions(products, provider, *, progress_callback=None, cancel_token=None):
    pending = [p for p in products if p.condition == "확인 필요" or not p.condition.strip()]
    updates = []
    for index, product in enumerate(pending):
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        result = provider.analyze_condition(prepare_condition_images(product))
        updates.append((product, result))
        if progress_callback:
            progress_callback(int((index + 1) * 100 / len(pending)))
    # Do not leave a partially assessed batch when an API call fails.
    for product, result in updates:
        product.condition = result['condition']
        old_notes = product.condition_notes
        product.condition_notes = result['condition_notes']
        if old_notes and old_notes in product.description:
            product.description = product.description.replace(old_notes, product.condition_notes)
        elif product.condition_notes not in product.description:
            product.description = product.description.rstrip() + '\n' + product.condition_notes
    return len(updates)
