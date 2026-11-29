import sounddevice as sd

# Use the reported device indices to distinguish audio inputs from outputs; this query does not
# play or record audio.
# sd is the sounddevice module. With no device index, query_devices asks PortAudio for the device
# list and capabilities, including input and output channel counts. The outer print displays that
# information and does not select a default device.
print(sd.query_devices())
