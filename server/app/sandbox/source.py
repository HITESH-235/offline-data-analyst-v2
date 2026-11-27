"""The custom verifier accepts only a frame acquired from one concrete catalog source."""
from app.services.dataset_manager import DatasetManager


class SingleSourceInput:
    def __init__(self, dataset_id):
        dataset = DatasetManager.get_dataset(None, dataset_id)
        if not dataset:
            raise ValueError('Select one concrete catalog source for custom analysis.')
        frame = DatasetManager.load_dataset_dataframe(dataset)
        if frame.attrs.get('joined_source') or frame.attrs.get('joined_aggregation'):
            raise ValueError('Custom joined input cannot establish population and grain.')
        self.dataset_id = dataset_id
        self.frame = frame


def verified_frame(source, dataset_id=None):
    if not isinstance(source, SingleSourceInput) or (dataset_id is not None and source.dataset_id != dataset_id):
        raise ValueError('Custom verification requires a verified single-source catalog input. Joined or unbound frames are unsupported.')
    if source.frame.attrs.get('joined_source') or source.frame.attrs.get('joined_aggregation'):
        raise ValueError('Custom joined input cannot establish population and grain.')
    return source.frame
