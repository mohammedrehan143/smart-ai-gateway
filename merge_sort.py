"""Clean, production-ready Merge Sort implementation."""

from __future__ import annotations

from typing import List, TypeVar

T = TypeVar("T")


def merge(left: List[T], right: List[T]) -> List[T]:
    """Merges two sorted lists into a single sorted list."""
    result: List[T] = []
    i = 0
    j = 0
    while i < len(left) and j < len(right):
        if left[i] <= right[j]:
            result.append(left[i])
            i += 1
        else:
            result.append(right[j])
            j += 1
    result.extend(left[i:])
    result.extend(right[j:])
    return result


def merge_sort(items: List[T]) -> List[T]:
    """Returns a new list containing the elements of `items` sorted in ascending order."""
    if len(items) <= 1:
        return list(items)
    mid = len(items) // 2
    left_sorted = merge_sort(items[:mid])
    right_sorted = merge_sort(items[mid:])
    return merge(left_sorted, right_sorted)


if __name__ == "__main__":
    sample = [38, 27, 43, 3, 9, 82, 10]
    sorted_sample = merge_sort(sample)
    print(f"Original: {sample}")
    print(f"Sorted:   {sorted_sample}")
    assert sorted_sample == sorted(sample)
