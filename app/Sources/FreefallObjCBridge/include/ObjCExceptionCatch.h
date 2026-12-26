#import <CoreAudio/CoreAudio.h>
#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Runs `block` inside an Objective-C `@try/@catch` so NSException throws from
/// Apple frameworks (such as AVFAudio's `installTapOnBus:` when no input
/// hardware exists) are converted into a Swift-catchable NSError instead of
/// unwinding through Swift callers.
BOOL FreefallTryObjC(void (NS_NOESCAPE ^block)(void), NSError * _Nullable * _Nullable error);

/// Opaque ARC-managed token retaining the exact heap-copied Objective-C
/// `AudioObjectPropertyListenerBlock` registered with CoreAudio.
@interface FreefallHALListenerToken : NSObject
@end

/// Registers a CoreAudio HAL property listener block and returns an opaque
/// token holding the exact copied block so removal matches identical identity
/// without Swift re-bridging thunks.
FreefallHALListenerToken * _Nullable FreefallHALAddPropertyListenerBlock(
    AudioObjectID objectID,
    const AudioObjectPropertyAddress *address,
    dispatch_queue_t _Nullable queue,
    AudioObjectPropertyListenerBlock listener,
    OSStatus *outStatus
);

/// Symmetrically removes a CoreAudio HAL property listener block registered via
/// `FreefallHALAddPropertyListenerBlock`.
OSStatus FreefallHALRemovePropertyListenerBlock(
    AudioObjectID objectID,
    const AudioObjectPropertyAddress *address,
    dispatch_queue_t _Nullable queue,
    FreefallHALListenerToken *token
);

NS_ASSUME_NONNULL_END
