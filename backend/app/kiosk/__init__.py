"""The status screen on HDMI: display only, the same picture on every box of the system.

``status``      what the main box says about itself (also when the screen saver starts)
``source``      which box is the main one, and its answer
``supervisor``  notices a display being plugged in and runs ``display`` while it is there
``display``     a small program of its own that draws the picture (``draw``) straight to the HDMI
                output (``drm``): no browser and no desktop, and never inside the audio process
"""
