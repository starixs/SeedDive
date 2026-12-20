#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Runs `block` inside an Objective-C `@try/@catch` so NSException throws from
/// Apple frameworks (such as AVFAudio's `installTapOnBus:` when no input
/// hardware exists) are converted into a Swift-catchable NSError instead of
/// unwinding through Swift callers.
BOOL FreefallTryObjC(void (NS_NOESCAPE ^block)(void), NSError * _Nullable * _Nullable error);

NS_ASSUME_NONNULL_END
